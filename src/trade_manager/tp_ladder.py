"""Per-user TP split settings and confirmed mock-only TP ladder plans."""

from __future__ import annotations

import json
import hashlib
import os
import secrets
import tempfile
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from .auth import authorized_private
from .close_preview import TicketPlan, VolumeRules
from .close_recovery import CloseCommandReplay, CloseJournalError, CloseRecoveryJournal
from .config import AppConfig
from .models import PositionProvider, PositionProviderUnavailable, PositionSnapshot
from .mock_execution import MockCloseSimulator
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .mt5_execution import MT5TradeExecutor

DEFAULT_SPLIT = (50, 30, 20)
HANDLER_KEY = "tp_ladder_handler"
CALLBACK_PREFIX = "tp-ladder:"
MAX_ASSIGNMENT_STATES = 200_000


class SettingsStoreError(Exception):
    """Settings state could not be safely read or persisted."""


class UserSplitStore:
    """Small atomic JSON store keyed by Telegram user ID, not trade state."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def get(self, user_id: int) -> tuple[int, int, int]:
        data = self._load()
        raw = data.get(str(user_id))
        if raw is None:
            return DEFAULT_SPLIT
        if (not isinstance(raw, list) or len(raw) != 3
                or any(type(value) is not int or value <= 0 for value in raw)
                or sum(raw) != 100):
            raise SettingsStoreError("saved split is invalid")
        return raw[0], raw[1], raw[2]

    def set(self, user_id: int, split: tuple[int, int, int]) -> None:
        if len(split) != 3 or any(value <= 0 for value in split) or sum(split) != 100:
            raise ValueError("TP split must contain three positive percentages totaling 100")
        data = self._load()
        data[str(user_id)] = list(split)
        self._write(data)

    def reset(self, user_id: int) -> None:
        data = self._load()
        data.pop(str(user_id), None)
        self._write(data)

    def _load(self) -> dict[str, object]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise SettingsStoreError("settings file is unreadable") from error
        if not isinstance(raw, dict) or any(not isinstance(key, str) for key in raw):
            raise SettingsStoreError("settings file has an invalid format")
        return raw

    def _write(self, data: dict[str, object]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(prefix="tp-settings-", dir=self.path.parent)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    json.dump(data, stream, sort_keys=True)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        except OSError as error:
            raise SettingsStoreError("settings could not be saved") from error


@dataclass(frozen=True, slots=True)
class LadderPortion:
    target: Decimal
    requested_percentage: int
    planned_volume: Decimal
    actual_percentage: Decimal


@dataclass(frozen=True, slots=True)
class LadderPlan:
    token: str
    user_id: int
    chat_id: int
    environment: str
    ticket: int
    position_id: int | None
    symbol: str
    direction: str
    starting_volume: Decimal
    quote: Decimal
    targets: tuple[Decimal, Decimal, Decimal]
    split: tuple[int, int, int]
    portions: tuple[LadderPortion, LadderPortion, LadderPortion]
    expires_at: float


@dataclass(slots=True)
class LadderWizard:
    user_id: int
    chat_id: int
    targets: tuple[Decimal, ...] | None = None
    ticket: int | None = None
    expires_at: float = 0.0
    mode: str = "single"
    selected_side: str | None = None


@dataclass(frozen=True, slots=True)
class BatchTicketPlan:
    ticket: int
    position_id: int | None
    symbol: str
    direction: str
    volume: Decimal
    current_take_profit: Decimal | None
    current_stop_loss: Decimal | None
    origin: str
    target_index: int
    target: Decimal
    entry_price: Decimal


@dataclass(frozen=True, slots=True)
class BatchIneligible:
    ticket: int
    reason: str
    entry_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class BatchTPPreview:
    token: str
    user_id: int
    chat_id: int
    environment: str
    side: str
    symbol: str
    split: tuple[int, int, int]
    weights: tuple[Decimal, ...]
    targets: tuple[Decimal, ...]
    total_volume: Decimal
    requested_volumes: tuple[Decimal, ...]
    assigned_volumes: tuple[Decimal, ...]
    assignments: tuple[BatchTicketPlan, ...]
    ineligible: tuple[BatchIneligible, ...]
    expires_at: float


class TPLadderHandler:
    """Settings and confirmation-only simulated ladder planner."""

    def __init__(
        self, config: AppConfig, provider: PositionProvider, *, rules: VolumeRules | None = None,
        simulator: MockCloseSimulator | None = None,
        recovery_journal: CloseRecoveryJournal | None = None,
        executor: MT5TradeExecutor | None = None,
        clock=time.monotonic,
    ) -> None:
        self.config = config
        self.provider = provider
        self.clock = clock
        self.simulator = simulator
        self.recovery_journal = recovery_journal
        self.executor = executor
        self.rules = rules or VolumeRules(config.symbol, Decimal("0.01"), Decimal("100"), Decimal("0.01"))
        if self.rules.symbol != config.symbol:
            raise ValueError("TP ladder volume rules must match the configured symbol")
        self.settings = UserSplitStore(config.user_settings_path)
        self._editing: dict[tuple[int, int], bool] = {}
        self._wizards: dict[tuple[int, int], LadderWizard] = {}
        self._pending: dict[str, LadderPlan] = {}
        self._batch_pending: dict[str, BatchTPPreview] = {}
        self.confirmed_plans: list[LadderPlan] = []
        self.confirmed_batch_plans: list[BatchTPPreview] = []

    async def settings_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        message, user, chat = update.effective_message, update.effective_user, update.effective_chat
        if message is None or user is None or chat is None:
            return
        if not self._authorized(user.id, chat.type):
            await message.reply_text("This command is available only to the authorized user in a private chat.")
            return
        try:
            split = self.settings.get(user.id)
        except SettingsStoreError:
            await message.reply_text("Settings are unavailable because the saved state could not be read safely.")
            return
        await message.reply_text(self._settings_text(split), reply_markup=_settings_keyboard())

    async def tp_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message, user, chat = update.effective_message, update.effective_user, update.effective_chat
        if message is None or user is None or chat is None:
            return
        if not self._authorized(user.id, chat.type):
            await message.reply_text("This command is available only to the authorized user in a private chat.")
            return
        if not context.args:
            await message.reply_text(
                "Usage: /tp <TP1> [TP2 ... TPN]\nExample: /tp 2320.00 2330.00\n"
                "Send between 1 and the number of eligible open positions target prices."
            )
            return
        if not self._planning_enabled():
            await message.reply_text("TP batch is unavailable: no configured plan provider and executor. No request was sent.")
            return
        targets = _parse_targets(context.args)
        if targets is None:
            await message.reply_text("Usage: /tp <TP1> [TP2 ... TPN]\nExample: /tp 2320.00 2330.00")
            return
        await self._start_batch_assignment(user.id, chat.id, message, targets)

    async def single_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message, user, chat = update.effective_message, update.effective_user, update.effective_chat
        if message is None or user is None or chat is None:
            return
        if not self._authorized(user.id, chat.type):
            await message.reply_text("This command is available only to the authorized user in a private chat.")
            return
        try:
            split = self.settings.get(user.id)
        except SettingsStoreError:
            await message.reply_text("Settings are unavailable because the saved state could not be read safely.")
            return
        targets = _parse_three_targets(context.args) if context.args else None
        if context.args and targets is None:
            await message.reply_text("Usage: /tp_single <TP1> <TP2> <TP3>\nExample: /tp_single 2320.00 2330.00 2340.00")
            return
        await self._start_wizard(user.id, chat.id, message, targets, split)

    async def callback(self, update: Update) -> None:
        query, user, chat = update.callback_query, update.effective_user, update.effective_chat
        if query is None or not query.data:
            return
        if user is None or chat is None or not self._authorized(user.id, chat.type):
            await query.answer("Not authorized for this private request.", show_alert=True)
            return
        data = query.data
        if data == "settings:edit":
            self._editing[(user.id, chat.id)] = True
            self._wizards.pop((user.id, chat.id), None)
            await query.answer()
            if query.message is not None:
                await query.message.reply_text("Send three whole-number percentages in TP1 TP2 TP3 order, for example: 50 20 30. Use Cancel to stop.", reply_markup=_cancel_keyboard("settings:cancel"))
            return
        if data == "settings:reset":
            try:
                self.settings.reset(user.id)
                split = self.settings.get(user.id)
            except SettingsStoreError:
                await query.answer("Settings could not be saved.", show_alert=True)
                return
            self._editing.pop((user.id, chat.id), None)
            await query.answer("Reset to default.")
            if query.message is not None:
                await query.message.reply_text(self._settings_text(split), reply_markup=_settings_keyboard())
            return
        if data == "settings:cancel":
            self._editing.pop((user.id, chat.id), None)
            await query.answer("Cancelled.")
            if query.message is not None:
                await query.message.reply_text("Split edit cancelled.")
            return
        if data == "tp-ladder:cancel":
            self._wizards.pop((user.id, chat.id), None)
            await query.answer("Cancelled.")
            if query.message is not None:
                await query.message.reply_text("TP LADDER cancelled. No simulated plan was confirmed.")
            return
        if data == "tp-ladder:start":
            if not self._mock_enabled():
                await query.answer("TP LADDER is available only in mock mode.", show_alert=True)
                return
            await query.answer("Checking fresh simulated positions.")
            try:
                positions = self._fresh_positions()
            except Exception:
                if query.message is not None:
                    await query.message.reply_text("Simulated positions are unavailable.")
                return
            if not positions or not any(
                _is_basic_ladder_candidate(position, self.config.symbol, self.rules)
                for position in positions
            ):
                if query.message is not None:
                    await query.message.reply_text("No eligible positions for TP LADDER.")
                return
            if len({position.direction for position in positions if position.direction in {"BUY", "SELL"}}) > 1:
                if query.message is not None:
                    await query.message.reply_text("Action could not be performed: both BUY and SELL positions are open.")
                return
            if query.message is not None:
                await query.message.reply_text("Choose a mock TP plan type.", reply_markup=_mode_keyboard())
            return
        if data == "tp-ladder:single":
            await query.answer("Starting single-ticket TP ladder.")
            try:
                split = self.settings.get(user.id)
            except SettingsStoreError:
                if query.message is not None:
                    await query.message.reply_text("Settings are unavailable because the saved state could not be read safely.")
                return
            if query.message is not None:
                await self._start_wizard(user.id, chat.id, query.message, None, split)
            return
        if data == "tp-ladder:batch":
            await query.answer()
            self._wizards[(user.id, chat.id)] = LadderWizard(
                user_id=user.id,
                chat_id=chat.id,
                mode="batch",
                expires_at=self.clock() + self.config.confirmation_ttl_seconds,
            )
            if query.message is not None:
                await query.message.reply_text(
                    "Batch TP assignment: enter 1 to N target prices, where N is the eligible ticket count. "
                    "Example: 2320.00 2330.00",
                    reply_markup=_cancel_keyboard("tp-ladder:cancel"),
                )
            return
        if data.startswith("tp-ladder:ticket:"):
            await self._select_ticket(update, data)
            return
        if data.startswith("tp-ladder:confirm:"):
            await self._confirm(update, data)
            return
        if data.startswith("tp-ladder:cancel-plan:"):
            await self._cancel_plan(update, data)
            return
        if data.startswith("tp-ladder:side:"):
            await self._batch_side_selected(update, data)
            return
        if data.startswith("tp-ladder:confirm-batch:"):
            await self._confirm_batch(update, data)
            return
        if data.startswith("tp-ladder:cancel-batch:"):
            await self._cancel_batch(update, data)
            return
        await query.answer("This button is invalid or expired.", show_alert=True)

    async def text_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        message, user, chat = update.effective_message, update.effective_user, update.effective_chat
        if message is None or user is None or chat is None or chat.type != "private":
            return
        key = (user.id, chat.id)
        if self._editing.get(key):
            if not self._authorized(user.id, chat.type):
                await message.reply_text("This command is available only to the authorized user in a private chat.")
                return
            values = (message.text or "").split()
            split = _parse_split(values)
            if split is None:
                await message.reply_text("Invalid split. Enter three positive whole numbers totaling 100, for example: 50 20 30. Your saved split is unchanged; try again or Cancel.", reply_markup=_cancel_keyboard("settings:cancel"))
                return
            try:
                self.settings.set(user.id, split)
            except (SettingsStoreError, ValueError):
                await message.reply_text("The split could not be saved. Your prior setting is unchanged; try again or Cancel.", reply_markup=_cancel_keyboard("settings:cancel"))
                return
            self._editing.pop(key, None)
            await message.reply_text(f"Saved TP split: TP1 {split[0]}% · TP2 {split[1]}% · TP3 {split[2]}%")
            return
        wizard = self._wizards.get(key)
        if wizard is not None:
            if self.clock() >= wizard.expires_at:
                self._wizards.pop(key, None)
                await message.reply_text("This TP LADDER prompt expired. Send /tp to start again.")
                return
            if not self._authorized(user.id, chat.type):
                await message.reply_text("This command is available only to the authorized user in a private chat.")
                return
            if wizard.mode == "single" and wizard.ticket is None:
                return
            if wizard.mode == "batch" and wizard.targets is None:
                targets = _parse_targets((message.text or "").split())
                if targets is None:
                    await message.reply_text("Enter one or more positive target prices, up to the eligible ticket count. Example: 2320.00 2330.00. Use Cancel to stop.", reply_markup=_cancel_keyboard("tp-ladder:cancel"))
                    return
                wizard.targets = targets
                await self._build_batch_assignment(message, user.id, chat.id, wizard)
                return
            if wizard.mode != "single" or wizard.ticket is None:
                return
            targets = _parse_three_targets((message.text or "").split())
            if targets is None:
                await message.reply_text("Enter exactly three positive target prices: TP1 TP2 TP3. Example: 2320.00 2330.00 2340.00. Use Cancel to stop.", reply_markup=_cancel_keyboard("tp-ladder:cancel"))
                return
            wizard.targets = targets
            await self._make_preview(message, user.id, chat.id, wizard)

    async def _start_wizard(self, user_id: int, chat_id: int, message: object,
                            targets: tuple[Decimal, ...] | None,
                            split: tuple[int, int, int]) -> None:
        if not self._mock_enabled():
            await message.reply_text("TP LADDER is available only for local simulated positions.")
            return
        try:
            positions = tuple(position for position in self.provider.read_positions(self.config.symbol)
                              if position.symbol == self.config.symbol)
        except Exception:
            await message.reply_text("Simulated positions are unavailable; no plan was created.")
            return
        if not positions:
            await message.reply_text("No matching simulated positions are open.")
            return
        self._wizards[(user_id, chat_id)] = LadderWizard(
            user_id=user_id,
            chat_id=chat_id,
            targets=targets,
            expires_at=self.clock() + self.config.confirmation_ttl_seconds,
        )
        prompt = "Single-ticket TP ladder: choose one simulated ticket."
        if targets is not None:
            prompt += f"\nTargets entered: {_fmt(targets[0])}, {_fmt(targets[1])}, {_fmt(targets[2])}"
        prompt += f"\nSaved split: TP1 {split[0]}% · TP2 {split[1]}% · TP3 {split[2]}%"
        buttons = [[InlineKeyboardButton(
            f"Ticket {position.ticket} · {position.direction} · {_fmt(position.volume)} lots",
            callback_data=f"tp-ladder:ticket:{position.ticket}",
        )] for position in positions]
        buttons.append([InlineKeyboardButton("Cancel", callback_data="tp-ladder:cancel")])
        await message.reply_text(prompt, reply_markup=InlineKeyboardMarkup(buttons))

    async def _start_batch_assignment(
        self,
        user_id: int,
        chat_id: int,
        message: object,
        targets: tuple[Decimal, ...],
    ) -> None:
        if not self._planning_enabled():
            await message.reply_text("Batch TP assignment is unavailable in this environment.")
            return
        wizard = LadderWizard(
            user_id=user_id,
            chat_id=chat_id,
            targets=targets,
            mode="batch",
            expires_at=self.clock() + self.config.confirmation_ttl_seconds,
        )
        self._wizards[(user_id, chat_id)] = wizard
        await self._build_batch_assignment(message, user_id, chat_id, wizard)

    async def _build_batch_assignment(
        self, message: object, user_id: int, chat_id: int, wizard: LadderWizard
    ) -> None:
        if not self._planning_enabled():
            self._wizards.pop((user_id, chat_id), None)
            await message.reply_text("Batch TP assignment is unavailable in this environment.")
            return
        try:
            positions = self._fresh_positions()
        except Exception:
            self._wizards.pop((user_id, chat_id), None)
            await message.reply_text("Positions are unavailable.")
            return
        if not positions:
            self._wizards.pop((user_id, chat_id), None)
            await message.reply_text(f"No exact-symbol positions are open for {self.config.symbol}.")
            return
        sides = {position.direction for position in positions if position.direction in {"BUY", "SELL"}}
        if len(sides) > 1:
            self._wizards.pop((user_id, chat_id), None)
            await message.reply_text("Action could not be performed: both BUY and SELL positions are open.")
            return
        try:
            split = self.settings.get(user_id)
        except SettingsStoreError:
            self._wizards.pop((user_id, chat_id), None)
            await message.reply_text("Saved TP split is unavailable; no plan was created.")
            return
        side = wizard.selected_side or next(iter(sides), None)
        if side is None:
            reasons = tuple(BatchIneligible(position.ticket, "position side is invalid") for position in positions)
            await message.reply_text(_no_eligible_text(reasons))
            self._wizards.pop((user_id, chat_id), None)
            return
        await self._make_batch_preview(message, user_id, chat_id, wizard, positions, side, split)

    async def _make_batch_preview(
        self,
        message: object,
        user_id: int,
        chat_id: int,
        wizard: LadderWizard,
        positions: tuple[PositionSnapshot, ...],
        side: str,
        split: tuple[int, int, int],
    ) -> None:
        if not self._planning_enabled():
            self._wizards.pop((user_id, chat_id), None)
            await message.reply_text("Batch TP assignment is unavailable in this environment.")
            return
        targets = wizard.targets
        if targets is None:
            await message.reply_text("Enter at least one target price. Start a fresh /tp batch.")
            return
        if self.executor is not None:
            try:
                self.rules = self.executor.volume_rules(self.config.symbol)
            except Exception:
                await message.reply_text("Batch TP preview unavailable: verified broker volume rules could not be read.")
                return

        eligible, ineligible = _eligible_batch_positions(
            positions, side, self.rules, allow_ea=self.executor is not None,
        )
        if len(targets) > len(eligible):
            count = len(eligible)
            self._wizards.pop((user_id, chat_id), None)
            await message.reply_text(
                f"There are {count} eligible open positions for {side}. Use between 1 and {count} prices: "
                "/tp <TP1> [TP2 ... TPN]."
            )
            return
        if not eligible:
            self._wizards.pop((user_id, chat_id), None)
            await message.reply_text(_no_eligible_text(ineligible))
            return
        try:
            _validate_target_order(side, targets)
        except ValueError as error:
            self._wizards.pop((user_id, chat_id), None)
            await message.reply_text(f"Batch TP preview declined: {error}. No plan was created.")
            return
        weights = _target_weights(len(targets), split)
        valid_targets: dict[int, tuple[int, ...]] = {}
        pair_reasons: dict[int, list[str]] = {}
        for position in eligible:
            allowed: list[int] = []
            for target_index, target in enumerate(targets):
                try:
                    _validate_targets(position, (target,), require_entry=True)
                    if self.executor is not None:
                        reason = self.executor.validate_take_profit_context(
                            position.symbol, position.direction, target,
                        )
                        if reason:
                            raise ValueError(reason)
                    allowed.append(target_index)
                except PositionProviderUnavailable as error:
                    self._wizards.pop((user_id, chat_id), None)
                    await message.reply_text(_tp_quote_unavailable_text(error, stage="preview"))
                    return
                except ValueError as error:
                    pair_reasons.setdefault(position.ticket, []).append(f"TP{target_index + 1}: {error}")
            if allowed:
                valid_targets[position.ticket] = tuple(allowed)
            else:
                ineligible = (*ineligible, BatchIneligible(
                    position.ticket,
                    "; ".join(pair_reasons.get(position.ticket, ("no target is valid for this entry price",))),
                    position.entry_price,
                ))
        eligible = tuple(position for position in eligible if position.ticket in valid_targets)
        if not eligible:
            self._wizards.pop((user_id, chat_id), None)
            await message.reply_text(_no_eligible_text(tuple(ineligible)))
            return
        try:
            target_indexes, assigned_volumes = assign_whole_tickets(
                eligible, weights, valid_targets=valid_targets,
            )
        except ValueError as error:
            self._wizards.pop((user_id, chat_id), None)
            await message.reply_text(
                f"Batch TP preview declined: {error}. Use fewer targets or different prices; no writes were sent."
            )
            return

        total_volume = sum((position.volume for position in eligible), Decimal("0"))
        requested_volumes = tuple(total_volume * weight / Decimal(100) for weight in weights)
        assignments = tuple(
            BatchTicketPlan(
                ticket=position.ticket,
                position_id=position.position_id,
                symbol=position.symbol,
                direction=position.direction,
                volume=position.volume,
                current_take_profit=position.take_profit,
                current_stop_loss=position.stop_loss,
                origin=position.origin,
                target_index=target_index,
                target=targets[target_index],
                entry_price=position.entry_price,
            )
            for position, target_index in zip(eligible, target_indexes)
        )
        token = secrets.token_urlsafe(24)
        preview = BatchTPPreview(
            token=token,
            user_id=user_id,
            chat_id=chat_id,
            environment=self.config.environment,
            side=side,
            symbol=self.config.symbol,
            split=split,
            weights=weights,
            targets=targets,
            total_volume=total_volume,
            requested_volumes=requested_volumes,
            assigned_volumes=assigned_volumes,
            assignments=assignments,
            ineligible=ineligible,
            expires_at=self.clock() + self.config.confirmation_ttl_seconds,
        )
        self._batch_pending[token] = preview
        self._wizards.pop((user_id, chat_id), None)
        preview_text = _format_batch_preview(preview)
        if len(preview_text) > 3900:
            self._batch_pending.pop(token, None)
            await message.reply_text(
                "Batch TP preview is too large to display safely. Reduce the number of eligible tickets and request a fresh preview."
            )
            return
        total = preview.total_volume
        await message.reply_text(preview_text, reply_markup=_batch_plan_keyboard(token))

    async def _batch_side_selected(self, update: Update, data: str) -> None:
        query, user, chat = update.callback_query, update.effective_user, update.effective_chat
        assert query is not None and user is not None and chat is not None
        del data
        self._wizards.pop((user.id, chat.id), None)
        await query.answer("Side selection is disabled for mixed-side baskets.", show_alert=True)
        if query.message is not None:
            await query.message.reply_text(
                "Action could not be performed: both BUY and SELL positions are open."
            )

    async def _confirm_batch(self, update: Update, data: str) -> None:
        query, user, chat = update.callback_query, update.effective_user, update.effective_chat
        assert query is not None and user is not None and chat is not None
        if not self._planning_enabled():
            await query.answer("Batch TP is unavailable in this environment.", show_alert=True)
            return
        if query.message is None:
            await query.answer("This batch plan cannot be confirmed from this message.", show_alert=True)
            return
        token = data.rsplit(":", 1)[1]
        preview = self._batch_pending.get(token)
        if (preview is None or preview.user_id != user.id or preview.chat_id != chat.id
                or preview.environment != self.config.environment):
            await query.answer("This batch plan is invalid, expired, or already used.", show_alert=True)
            return
        if self.clock() >= preview.expires_at:
            self._batch_pending.pop(token, None)
            await query.answer("This batch plan is invalid, expired, or already used.", show_alert=True)
            return
        self._batch_pending.pop(token, None)
        await query.answer("Revalidating the approved ticket assignments.")
        try:
            positions = self._fresh_positions()
            if self.executor is not None:
                self.rules = self.executor.volume_rules(self.config.symbol)
            _revalidate_batch(preview, positions, self.rules)
            if self.executor is not None:
                for assignment in preview.assignments:
                    reason = self.executor.validate_take_profit_context(
                        assignment.symbol, assignment.direction, assignment.target,
                    )
                    if reason:
                        raise ValueError("broker TP constraints changed")
        except PositionProviderUnavailable as error:
            await query.message.reply_text(_tp_quote_unavailable_text(error, stage="confirmation"))
            return
        except Exception:
            await query.message.reply_text(
                "Batch TP confirmation rejected: a previewed ticket, side, volume, entry, SL, TP, or quote changed. "
                "Nothing was sent. Send /tp for a fresh preview."
            )
            return
        if len({p.direction for p in positions if p.direction in {"BUY", "SELL"}}) > 1:
            await query.message.reply_text("Action could not be performed: both BUY and SELL positions are open.")
            return
        if self.executor is not None:
            await query.message.reply_text(self._execute_mt5_tp_batch(preview, positions))
            return
        if self.simulator is not None and self.recovery_journal is not None:
            await query.message.reply_text(self._execute_mock_tp_batch(preview, positions))
            return
        self.confirmed_batch_plans.append(preview)
        await query.message.reply_text(
            f"SIMULATED batch TP plan confirmed for {preview.side} {preview.total_volume} lots across "
            f"{len(preview.assignments)} tickets. The assignments are fixed. No TP was changed, "
            "no prices were monitored, no positions were closed, and no MT5 write occurred."
        )

    def _execute_mock_tp_batch(
        self, preview: BatchTPPreview, positions: tuple[PositionSnapshot, ...],
    ) -> str:
        assert self.simulator is not None and self.recovery_journal is not None
        if self.recovery_journal.block_message:
            return self.recovery_journal.block_message
        action_id = hashlib.sha256(preview.token.encode("utf-8")).hexdigest()
        by_ticket = {p.ticket: p for p in positions if p.symbol == preview.symbol}
        plans = tuple(
            TicketPlan(
                ticket=item.ticket, position_id=item.position_id, symbol=item.symbol,
                direction=item.direction, volume=item.volume,
                origin=by_ticket[item.ticket].origin, requested_volume=None,
                requested_percentage=Decimal("0"), planned_volume=None,
                planned_percentage=None, remaining_volume=item.volume, skip_reason=None,
                entry_price=item.entry_price,
            )
            for item in preview.assignments
        )
        try:
            self.recovery_journal.prepare(
                action_id=action_id, confirmation_digest=action_id,
                user_id=preview.user_id, chat_id=preview.chat_id,
                environment=preview.environment, action="set_tp", symbol=preview.symbol,
                tickets=plans,
            )
        except (CloseCommandReplay, CloseJournalError):
            return "SIMULATED TP update blocked: recovery intent could not be recorded. No TP changed."

        rows: list[str] = []
        unresolved = False
        for index, assignment in enumerate(preview.assignments):
            current = by_ticket[assignment.ticket]
            try:
                self.recovery_journal.begin_protection_dispatch(
                    action_id, assignment.ticket, kind="TP", target=assignment.target,
                )
            except CloseJournalError:
                rows.append(f"Ticket {assignment.ticket}: not dispatched; TP intent could not be recorded.")
                unresolved = True
                break
            try:
                receipt = self.simulator.execute_take_profit(assignment.ticket, assignment.target, current)
                fresh = self._fresh_positions()
                matches = [p for p in fresh if p.symbol == preview.symbol and p.ticket == assignment.ticket]
                observed = matches[0] if len(matches) == 1 else None
            except Exception:
                receipt, observed = None, None
            identity_matches = bool(
                observed is not None
                and observed.position_id == current.position_id
                and observed.symbol == current.symbol
                and observed.direction == current.direction
                and observed.volume == current.volume
                and observed.stop_loss == current.stop_loss
            )
            if receipt is not None and receipt.kind == "success" and identity_matches and observed is not None and observed.take_profit == assignment.target:
                state, evidence = "VERIFIED", "fresh simulated state confirms assigned TP and preserves SL and volume"
                rows.append(
                    f"Ticket {assignment.ticket} (entry {_fmt(current.entry_price)}): TP verified {_display_level(current.take_profit)} → "
                    f"{_fmt(assignment.target)} ({_fmt(assignment.volume)} lots)."
                )
            elif receipt is not None and receipt.kind == "rejected" and identity_matches and observed is not None and (
                observed.take_profit == current.take_profit
            ):
                state, evidence = "REJECTED", receipt.detail + "; fresh fixture confirms TP unchanged"
                rows.append(f"Ticket {assignment.ticket} (entry {_fmt(current.entry_price)}): TP rejected; current TP verified unchanged.")
            else:
                state, evidence = "UNRESOLVED", "simulated TP result or fresh verification is uncertain"
                rows.append(f"Ticket {assignment.ticket} (entry {_fmt(current.entry_price)}): TP uncertain; batch halted. Do not retry before reconciliation.")
                unresolved = True
            try:
                self.recovery_journal.record_be(
                    action_id, assignment.ticket, state=state, evidence=evidence,
                    verified_stop_loss=observed.stop_loss if observed is not None and state == "VERIFIED" else None,
                    verified_take_profit=observed.take_profit if observed is not None and state == "VERIFIED" else None,
                )
            except CloseJournalError:
                rows.append(f"Ticket {assignment.ticket}: recovery result could not be recorded; reconciliation required.")
                unresolved = True
            if unresolved:
                for later in preview.assignments[index + 1:]:
                    rows.append(f"Ticket {later.ticket}: not processed after an uncertain TP outcome.")
                    try:
                        self.recovery_journal.record_be(
                            action_id, later.ticket, state="NOT_PROCESSED",
                            evidence="batch halted before TP dispatch",
                        )
                    except CloseJournalError:
                        pass
                break
        try:
            self.recovery_journal.finish(action_id, state="UNRESOLVED" if unresolved else "COMPLETED")
        except CloseJournalError:
            unresolved = True
            rows.append("Batch journal completion failed; do not retry until reconciled.")
        if not unresolved:
            self.confirmed_batch_plans.append(preview)
        return "SIMULATED batch TP results. No real trade or MT5 write occurred.\n" + "\n".join(rows)

    def _execute_mt5_tp_batch(
        self, preview: BatchTPPreview, positions: tuple[PositionSnapshot, ...],
    ) -> str:
        assert self.executor is not None and self.recovery_journal is not None
        if self.recovery_journal.block_message:
            return self.recovery_journal.block_message
        action_id = hashlib.sha256(preview.token.encode("utf-8")).hexdigest()
        by_ticket = {item.ticket: item for item in positions if item.symbol == preview.symbol}
        plans = tuple(TicketPlan(
            ticket=item.ticket, position_id=item.position_id, symbol=item.symbol,
            direction=item.direction, volume=item.volume, origin=item.origin,
            requested_volume=None, requested_percentage=Decimal("0"),
            planned_volume=None, planned_percentage=None, remaining_volume=item.volume,
            skip_reason=None, stop_loss=item.stop_loss, take_profit=item.take_profit,
            entry_price=item.entry_price,
        ) for assignment in preview.assignments for item in (by_ticket[assignment.ticket],))
        try:
            self.recovery_journal.prepare(
                action_id=action_id, confirmation_digest=action_id,
                user_id=preview.user_id, chat_id=preview.chat_id,
                environment=preview.environment, action="set_tp", symbol=preview.symbol,
                tickets=plans,
            )
        except (CloseCommandReplay, CloseJournalError):
            return "Broker TP batch blocked: recovery intent could not be recorded. No request was sent."

        rows: list[str] = []
        unresolved = False
        for index, assignment in enumerate(preview.assignments):
            current = by_ticket[assignment.ticket]
            try:
                receipt = self.executor.modify_tp(current, assignment.target, action_id=action_id)
            except Exception:
                receipt = None
                try:
                    self.recovery_journal.record_be(
                        action_id, assignment.ticket, state="UNRESOLVED",
                        evidence="executor raised; TP dispatch outcome cannot be established",
                    )
                except CloseJournalError:
                    pass
            if receipt is not None and receipt.kind == "verified":
                rows.append(
                    f"Ticket {assignment.ticket} (entry {_fmt(current.entry_price)}): TP VERIFIED {current.take_profit} → {assignment.target}; "
                    f"SL {current.stop_loss} unchanged; {current.volume} lots."
                )
            elif receipt is not None and receipt.kind == "rejected":
                rows.append(f"Ticket {assignment.ticket} (entry {_fmt(current.entry_price)}): TP REJECTED — {receipt.reason}; no retry sent.")
            else:
                rows.append(f"Ticket {assignment.ticket} (entry {_fmt(current.entry_price)}): TP UNCERTAIN — no retry; reconciliation required.")
                unresolved = True
            if unresolved:
                for later in preview.assignments[index + 1:]:
                    rows.append(f"Ticket {later.ticket}: NOT PROCESSED — batch halted for reconciliation.")
                    try:
                        self.recovery_journal.record_be(
                            action_id, later.ticket, state="NOT_PROCESSED",
                            evidence="batch halted after uncertain broker TP result",
                        )
                    except CloseJournalError:
                        pass
                break
        try:
            self.recovery_journal.finish(action_id, state="UNRESOLVED" if unresolved else "COMPLETED")
        except CloseJournalError:
            rows.append("TP batch completion could not be recorded; reconcile before another write.")
        return f"{self.config.environment.upper()} batch TP results. No position was opened, closed, or monitored.\n" + "\n".join(rows)

    async def _cancel_batch(self, update: Update, data: str) -> None:
        query, user, chat = update.callback_query, update.effective_user, update.effective_chat
        assert query is not None and user is not None and chat is not None
        token = data.rsplit(":", 1)[1]
        preview = self._batch_pending.get(token)
        if preview is not None and preview.user_id == user.id and preview.chat_id == chat.id:
            self._batch_pending.pop(token, None)
        await query.answer("Cancelled.")
        if query.message is not None:
            await query.message.reply_text("Batch TP plan cancelled. No plan was confirmed.")

    async def _select_ticket(self, update: Update, data: str) -> None:
        query, user, chat = update.callback_query, update.effective_user, update.effective_chat
        assert query is not None and user is not None and chat is not None
        if not self._mock_enabled():
            await query.answer("Single-ticket plans are available only in mock mode.", show_alert=True)
            return
        try:
            ticket = int(data.rsplit(":", 1)[1])
        except ValueError:
            await query.answer("Invalid ticket selection.", show_alert=True)
            return
        key = (user.id, chat.id)
        wizard = self._wizards.get(key)
        if wizard is None or wizard.mode != "single":
            await query.answer("This selection expired. Send /tp to start again.", show_alert=True)
            return
        if self.clock() >= wizard.expires_at:
            self._wizards.pop(key, None)
            await query.answer("This TP LADDER prompt expired. Send /tp to start again.", show_alert=True)
            return
        try:
            positions = self._fresh_positions()
        except Exception:
            await query.answer("Simulated positions are unavailable.", show_alert=True)
            return
        position = next((item for item in positions if item.ticket == ticket), None)
        if position is None:
            self._wizards.pop(key, None)
            await query.answer("That ticket is no longer open. Start a fresh /tp flow.", show_alert=True)
            return
        wizard.ticket = ticket
        await query.answer("Ticket selected.")
        if wizard.targets is None:
            if query.message is not None:
                await query.message.reply_text(f"Ticket {ticket} selected. Enter TP1 TP2 TP3 prices in that order. Example: 2320.00 2330.00 2340.00", reply_markup=_cancel_keyboard("tp-ladder:cancel"))
        else:
            await self._make_preview(query.message, user.id, chat.id, wizard)

    async def _make_preview(self, message: object, user_id: int, chat_id: int, wizard: LadderWizard) -> None:
        try:
            positions = self._fresh_positions()
            position = next(item for item in positions if item.ticket == wizard.ticket)
            split = self.settings.get(user_id)
            _validate_targets(position, wizard.targets)
            portions = plan_ladder(position.volume, split, wizard.targets, rules=self.rules)
        except (StopIteration, ValueError, InvalidOperation, SettingsStoreError) as error:
            reason = str(error) or "selected ticket is no longer open"
            self._wizards.pop((user_id, chat_id), None)
            await message.reply_text(f"TP LADDER preview declined: {reason}. No simulated plan was created.")
            return
        except Exception:
            self._wizards.pop((user_id, chat_id), None)
            await message.reply_text("TP LADDER preview unavailable because the simulated position could not be read.")
            return
        assert wizard.targets is not None and wizard.ticket is not None
        token = secrets.token_urlsafe(24)
        plan = LadderPlan(token, user_id, chat_id, self.config.environment,
                          position.ticket, position.position_id, position.symbol,
                          position.direction, position.volume, position.current_price,
                          wizard.targets, split, portions, self.clock() + self.config.confirmation_ttl_seconds)
        self._pending[token] = plan
        self._wizards.pop((user_id, chat_id), None)
        rows = [f"TP{index}: {_fmt(item.target)} · requested {item.requested_percentage}% · planned {_fmt(item.planned_volume)} lots · actual {_fmt(item.actual_percentage)}%" for index, item in enumerate(portions, 1)]
        text = (f"SIMULATED TP LADDER preview\nTicket: {position.ticket} · {position.direction} · {_fmt(position.volume)} lots\n"
                f"Saved split: TP1 {split[0]}% · TP2 {split[1]}% · TP3 {split[2]}%\n"
                f"Fresh mock quote: {_fmt(position.current_price)}\n" + "\n".join(rows) +
                "\nConfirm to save this mock plan. No prices will be monitored and no closes or MT5 writes will occur.")
        await message.reply_text(text, reply_markup=_plan_keyboard(token))

    async def _confirm(self, update: Update, data: str) -> None:
        query, user, chat = update.callback_query, update.effective_user, update.effective_chat
        assert query is not None and user is not None and chat is not None
        if not self._mock_enabled():
            await query.answer("Single-ticket plans are available only in mock mode.", show_alert=True)
            return
        if query.message is None:
            await query.answer("This plan cannot be confirmed from this message.", show_alert=True)
            return
        token = data.rsplit(":", 1)[1]
        plan = self._pending.get(token)
        if plan is None or plan.user_id != user.id or plan.chat_id != chat.id:
            await query.answer("This plan is invalid, expired, or already used.", show_alert=True)
            return
        if plan.environment != self.config.environment or self.clock() >= plan.expires_at:
            self._pending.pop(token, None)
            await query.answer("This plan is invalid, expired, or already used.", show_alert=True)
            return
        # Consume before fresh read: one callback can never confirm twice.
        self._pending.pop(token, None)
        await query.answer("Revalidating the selected mock ticket.")
        try:
            position = next(item for item in self._fresh_positions() if item.ticket == plan.ticket)
            if (position.position_id != plan.position_id or position.symbol != plan.symbol
                    or position.direction != plan.direction or position.volume != plan.starting_volume):
                raise ValueError("ticket identity, side, symbol, or starting volume changed")
            _validate_targets(position, plan.targets)
        except Exception:
            await query.message.reply_text("TP LADDER confirmation rejected: the selected ticket or mock quote changed. No plan was confirmed.")
            return
        self.confirmed_plans.append(plan)
        await query.message.reply_text(
            f"SIMULATED TP LADDER confirmed for ticket {plan.ticket}. Saved split retained: "
            f"TP1 {plan.split[0]}% · TP2 {plan.split[1]}% · TP3 {plan.split[2]}%. "
            "This is a mock plan only; no prices were monitored, no positions were closed, and no MT5 write occurred."
        )

    async def _cancel_plan(self, update: Update, data: str) -> None:
        query, user, chat = update.callback_query, update.effective_user, update.effective_chat
        assert query is not None and user is not None and chat is not None
        token = data.rsplit(":", 1)[1]
        plan = self._pending.get(token)
        if plan is not None and plan.user_id == user.id and plan.chat_id == chat.id:
            self._pending.pop(token, None)
        await query.answer("Cancelled.")
        if query.message is not None:
            await query.message.reply_text("TP LADDER cancelled. No plan was confirmed.")

    def _fresh_positions(self) -> tuple[PositionSnapshot, ...]:
        return tuple(item for item in self.provider.read_positions(self.config.symbol)
                     if item.symbol == self.config.symbol)

    def _authorized(self, user_id: int, chat_type: str) -> bool:
        return authorized_private(self.config, user_id, chat_type)

    def _mock_enabled(self) -> bool:
        return (
            self.config.environment in {"local", "local-mock"}
            and self.config.provider_mode == "mock"
            and self.provider.is_simulated
        )

    def _planning_enabled(self) -> bool:
        if self._mock_enabled():
            return True
        if self.executor is None or self.config.environment not in {"uat", "prod"}:
            return False
        if self.recovery_journal is None or self.executor.recovery_journal is not self.recovery_journal:
            return False
        return self.config.environment == "uat" or self.config.prod_writes_enabled

    @staticmethod
    def _settings_text(split: tuple[int, int, int]) -> str:
        return f"TP1: {split[0]}%\nTP2: {split[1]}%\nTP3: {split[2]}%"


def assign_whole_tickets(
    positions: tuple[PositionSnapshot, ...],
    split: tuple[int | Decimal, ...],
    *, valid_targets: dict[int, tuple[int, ...]] | None = None,
) -> tuple[tuple[int, ...], tuple[Decimal, ...]]:
    """Assign every ticket to one nonempty target group with deterministic L1 minimization."""

    if not positions:
        raise ValueError("no eligible tickets are available for assignment")
    if not split or len(split) > len(positions):
        if valid_targets is not None:
            raise ValueError("valid ticket-to-target pairs cannot cover every requested target")
        raise ValueError("each target needs at least one eligible ticket")
    try:
        weights = tuple(Decimal(value) for value in split)
    except (InvalidOperation, ValueError, TypeError) as error:
        raise ValueError("target weights are invalid") from error
    if any(not value.is_finite() or value <= 0 for value in weights) or sum(weights) != 100:
        raise ValueError("target weights must be positive and total 100")
    ordered = tuple(sorted(positions, key=lambda item: item.ticket))
    total = sum((position.volume for position in ordered), Decimal("0"))
    target_count = len(weights)
    full_mask = (1 << target_count) - 1
    zero_volumes = tuple(Decimal("0") for _ in weights)
    # State retains target lots and non-empty groups. Lexicographic assignment
    # order breaks equal-cost ties by ticket then lower target number.
    states: dict[tuple[tuple[Decimal, ...], int], tuple[int, ...]] = {
        (zero_volumes, 0): ()
    }
    for position in ordered:
        next_states: dict[tuple[tuple[Decimal, ...], int], tuple[int, ...]] = {}
        for (volumes, mask), assigned in states.items():
            allowed = (valid_targets or {}).get(position.ticket, tuple(range(target_count)))
            for target_index in allowed:
                if target_index < 0 or target_index >= target_count:
                    raise ValueError("valid ticket-to-target map is invalid")
                updated = list(volumes)
                updated[target_index] += position.volume
                state = (tuple(updated), mask | (1 << target_index))
                assignment = assigned + (target_index,)
                prior = next_states.get(state)
                if prior is None or assignment < prior:
                    next_states[state] = assignment
            if len(next_states) > MAX_ASSIGNMENT_STATES:
                raise ValueError("ticket allocation is too large to solve safely in this mock flow")
        states = next_states

    requested = tuple(total * weight / Decimal(100) for weight in weights)
    best_assignment: tuple[int, ...] | None = None
    best_volumes: tuple[Decimal, ...] | None = None
    best_key: tuple[Decimal, tuple[int, ...]] | None = None
    for (volumes, mask), assignment in states.items():
        if mask != full_mask:
            continue
        difference = sum(
            (abs(actual - desired) for actual, desired in zip(volumes, requested)),
            Decimal("0"),
        )
        key = (difference, assignment)
        if best_key is None or key < best_key:
            best_key, best_assignment, best_volumes = key, assignment, volumes
    if best_assignment is None or best_volumes is None:
        raise ValueError("valid ticket-to-target pairs cannot cover every requested target")
    return best_assignment, best_volumes


def _target_weights(target_count: int, saved_split: tuple[int, int, int]) -> tuple[Decimal, ...]:
    if target_count < 1:
        raise ValueError("at least one target price is required")
    if target_count == 1:
        return (Decimal("100"),)
    if target_count == 2:
        first_two_total = Decimal(saved_split[0] + saved_split[1])
        first = Decimal(saved_split[0]) * Decimal(100) / first_two_total
        return (first, Decimal(100) - first)
    if target_count == 3:
        return tuple(Decimal(value) for value in saved_split)
    equal = Decimal(100) / Decimal(target_count)
    return tuple(equal for _ in range(target_count - 1)) + (
        Decimal(100) - equal * Decimal(target_count - 1),
    )


def _eligible_batch_positions(
    positions: tuple[PositionSnapshot, ...],
    side: str,
    rules: VolumeRules,
    *, allow_ea: bool = False,
) -> tuple[tuple[PositionSnapshot, ...], tuple[BatchIneligible, ...]]:
    counts: dict[int, int] = {}
    for position in positions:
        counts[position.ticket] = counts.get(position.ticket, 0) + 1
    eligible: list[PositionSnapshot] = []
    ineligible: list[BatchIneligible] = []
    for position in positions:
        reason: str | None = None
        volume = position.volume
        if position.ticket <= 0:
            reason = "invalid ticket"
        elif counts[position.ticket] > 1:
            reason = "duplicate ticket in fresh snapshot"
        elif position.origin != "manual" and not (allow_ea and position.origin == "ea"):
            reason = "position origin cannot be verified"
        elif position.direction not in {"BUY", "SELL"}:
            reason = "invalid position side"
        elif position.direction != side:
            reason = f"{position.direction} side excluded; selected {side}"
        elif not _valid_volume_rules(rules):
            reason = "fixture volume rules are invalid"
        elif not volume.is_finite() or volume <= 0:
            reason = "invalid position volume"
        elif volume < rules.minimum or volume > rules.maximum:
            reason = "volume outside fixture minimum/maximum"
        elif not _on_grid(volume, rules.step, rules.grid_origin):
            reason = "volume is not valid on fixture step"
        elif position.take_profit is not None and not position.take_profit.is_finite():
            reason = "current TP is invalid"
        elif position.current_price is None or not position.current_price.is_finite() or position.current_price <= 0:
            reason = "fresh mock quote unavailable"
        if reason is None:
            eligible.append(position)
        else:
            ineligible.append(BatchIneligible(position.ticket, reason))
    eligible.sort(key=lambda item: item.ticket)
    ineligible.sort(key=lambda item: (item.ticket, item.reason))
    return tuple(eligible), tuple(ineligible)


def _validate_target_order(side: str, targets: tuple[Decimal, ...]) -> None:
    if not targets or any(not price.is_finite() or price <= 0 for price in targets):
        raise ValueError("target prices must be finite and positive")
    if side == "BUY" and any(left >= right for left, right in zip(targets, targets[1:])):
        raise ValueError("BUY targets must be strictly increasing")
    if side == "SELL" and any(left <= right for left, right in zip(targets, targets[1:])):
        raise ValueError("SELL targets must be strictly decreasing")
    if side not in {"BUY", "SELL"}:
        raise ValueError("select BUY or SELL")


def _revalidate_batch(
    preview: BatchTPPreview,
    fresh_positions: tuple[PositionSnapshot, ...],
    rules: VolumeRules,
) -> None:
    if not _valid_volume_rules(rules):
        raise ValueError("fixture volume rules changed")
    exact = tuple(position for position in fresh_positions if position.symbol == preview.symbol)
    by_ticket: dict[int, list[PositionSnapshot]] = {}
    for position in exact:
        by_ticket.setdefault(position.ticket, []).append(position)
    _validate_target_order(preview.side, preview.targets)
    for assignment in preview.assignments:
        matches = by_ticket.get(assignment.ticket, [])
        if len(matches) != 1:
            raise ValueError("approved ticket missing or ambiguous")
        position = matches[0]
        if (
            position.position_id != assignment.position_id
            or position.symbol != assignment.symbol
            or position.direction != assignment.direction
            or position.direction != preview.side
            or position.volume != assignment.volume
            or position.take_profit != assignment.current_take_profit
            or position.stop_loss != assignment.current_stop_loss
            or position.origin != assignment.origin
            or position.entry_price != assignment.entry_price
            or assignment.target != preview.targets[assignment.target_index]
        ):
            raise ValueError("approved ticket state changed")
        if not _on_grid(position.volume, rules.step, rules.grid_origin):
            raise ValueError("approved ticket volume is no longer valid")
        _validate_targets(position, preview.targets)
        _validate_targets(position, (assignment.target,), require_entry=True)


def _format_batch_preview(preview: BatchTPPreview) -> str:
    lines = [
        f"{('SIMULATED ' if preview.environment in {'local', 'local-mock'} else '')}BATCH TP ASSIGNMENT PREVIEW",
        f"Environment: {preview.environment}",
        f"{preview.symbol} · {preview.side} · {_fmt(preview.total_volume)} eligible lots",
        f"Saved split: TP1 {preview.split[0]}% · TP2 {preview.split[1]}% · TP3 {preview.split[2]}%",
        "Requested target weights: " + " · ".join(
            f"TP{index + 1} {_fmt_pct(weight)}%" for index, weight in enumerate(preview.weights)
        ),
        "Confirmed tickets: " + ", ".join(str(item.ticket) for item in preview.assignments),
    ]
    exact_split = True
    for index, target in enumerate(preview.targets):
        requested = preview.requested_volumes[index]
        assigned = preview.assigned_volumes[index]
        actual_pct = assigned / preview.total_volume * Decimal(100)
        delta = assigned - requested
        matched = delta == 0
        exact_split = exact_split and matched
        lines.append(
            f"\nTP{index + 1} · { _fmt(target) } · requested {_fmt_pct(preview.weights[index])}% "
            f"({_fmt(requested)} lots) · assigned {_fmt(assigned)} lots "
            f"({ _fmt_pct(actual_pct) }%) · difference {_fmt(delta)} lots"
        )
        group = [item for item in preview.assignments if item.target_index == index]
        if not group:
            lines.append("EMPTY — no tickets assigned.")
        for item in group:
            lines.append(
                f"Ticket {item.ticket} (entry {_fmt(item.entry_price)}): TP {_display_level(item.current_take_profit)} → "
                f"{_fmt(item.target)} · {_fmt(item.volume)} lots · {item.origin} origin · "
                f"SL {_display_level(item.current_stop_loss)} unchanged"
            )
        if not matched:
            lines.append("Split not matched exactly for this target.")
    lines.append("\nRequested split matched exactly." if exact_split else "\nRequested split cannot be matched exactly with whole tickets.")
    if preview.ineligible:
        lines.append("\nIneligible tickets:")
        lines.extend(
            f"Ticket {item.ticket} (entry {_fmt(item.entry_price)}): {item.reason}."
            if item.entry_price is not None else f"Ticket {item.ticket}: {item.reason}."
            for item in preview.ineligible
        )
    lines.append(
        "\nConfirm to simulate this batch plan. No TP will be changed and no positions will be closed."
        if preview.environment in {"local", "local-mock"}
        else "\nConfirm to apply these TP-only updates to the listed tickets. SL and volume must remain unchanged."
    )
    return "\n".join(lines)


def _no_eligible_text(ineligible: tuple[BatchIneligible, ...]) -> str:
    lines = ["Batch TP preview declined: no eligible tickets for this side."]
    lines.extend(
        f"Ticket {item.ticket} (entry {_fmt(item.entry_price)}): {item.reason}."
        if item.entry_price is not None else f"Ticket {item.ticket}: {item.reason}."
        for item in ineligible
    )
    return "\n".join(lines)


def _display_level(value: Decimal | None) -> str:
    return "Unavailable" if value is None else _fmt(value)


def _valid_volume_rules(rules: VolumeRules) -> bool:
    values = (rules.minimum, rules.maximum, rules.step, rules.grid_origin)
    return (
        all(value.is_finite() for value in values)
        and rules.minimum > 0
        and rules.maximum >= rules.minimum
        and rules.step > 0
    )


def _is_basic_ladder_candidate(
    position: PositionSnapshot, symbol: str, rules: VolumeRules
) -> bool:
    return (
        position.ticket > 0
        and position.symbol == symbol
        and position.direction in {"BUY", "SELL"}
        and _valid_volume_rules(rules)
        and position.volume.is_finite()
        and rules.minimum <= position.volume <= rules.maximum
        and _on_grid(position.volume, rules.step, rules.grid_origin)
        and (position.take_profit is None or position.take_profit.is_finite())
        and position.current_price.is_finite()
        and position.current_price > 0
    )


def plan_ladder(volume: Decimal, split: tuple[int, int, int], targets: tuple[Decimal, Decimal, Decimal], *, rules: VolumeRules | None = None, minimum: Decimal = Decimal("0.01"), maximum: Decimal = Decimal("100"), step: Decimal = Decimal("0.01")) -> tuple[LadderPortion, LadderPortion, LadderPortion]:
    grid_origin = Decimal("0")
    if rules is not None:
        minimum, maximum, step = rules.minimum, rules.maximum, rules.step
        grid_origin = rules.grid_origin
    if volume <= 0 or not volume.is_finite() or volume < minimum or volume > maximum:
        raise ValueError("starting volume is outside the supported range")
    if (not all(value.is_finite() for value in (minimum, maximum, step, grid_origin))
            or minimum <= 0 or maximum < minimum or step <= 0
            or len(split) != 3 or sum(split) != 100 or any(part <= 0 for part in split)):
        raise ValueError("saved split or volume step is invalid")
    if not _on_grid(volume, step, grid_origin):
        raise ValueError("starting volume is not valid on the volume step")
    planned: list[Decimal] = []
    remaining = volume
    for index, percentage in enumerate(split):
        raw = volume * Decimal(percentage) / Decimal(100)
        amount = remaining if index == 2 else ((raw - grid_origin) / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * step + grid_origin
        if amount < minimum or amount > maximum or not _on_grid(amount, step, grid_origin):
            raise ValueError(f"TP{index + 1} portion would be below the minimum or invalid on the volume step")
        remaining -= amount
        if index < 2 and (remaining < minimum or not _on_grid(remaining, step, grid_origin)):
            raise ValueError(f"interim remainder after TP{index + 1} would be invalid")
        planned.append(amount)
    if remaining != 0 or sum(planned) != volume:
        raise ValueError("three valid portions cannot add up to the starting volume")
    return tuple(LadderPortion(target, pct, amount, amount / volume * Decimal(100))
                 for target, pct, amount in zip(targets, split, planned))  # type: ignore[return-value]


def _on_grid(value: Decimal, step: Decimal, origin: Decimal = Decimal("0")) -> bool:
    units = (value - origin) / step
    return units == units.to_integral_value()


def _parse_split(values: list[str]) -> tuple[int, int, int] | None:
    if len(values) != 3 or any(not value.isascii() or not value.isdigit() for value in values):
        return None
    parsed = tuple(int(value) for value in values)
    if any(value <= 0 for value in parsed) or sum(parsed) != 100:
        return None
    return parsed  # type: ignore[return-value]


def _parse_targets(values: list[str]) -> tuple[Decimal, ...] | None:
    if not values:
        return None
    try:
        targets = tuple(Decimal(value) for value in values)
    except (InvalidOperation, ValueError):
        return None
    if any(not value.is_finite() or value <= 0 for value in targets):
        return None
    return targets


def _parse_three_targets(values: list[str]) -> tuple[Decimal, Decimal, Decimal] | None:
    targets = _parse_targets(values)
    if targets is None or len(targets) != 3:
        return None
    return targets[0], targets[1], targets[2]


def _validate_targets(
    position: PositionSnapshot,
    targets: tuple[Decimal, ...] | None,
    *,
    require_entry: bool = False,
) -> None:
    if targets is None:
        raise ValueError("at least one target price is required")
    quote = position.current_price
    if quote is None or not quote.is_finite() or quote <= 0:
        raise ValueError("fresh quote is invalid")
    if require_entry and (
        position.entry_price is None or not position.entry_price.is_finite()
        or position.entry_price <= 0
    ):
        raise ValueError("position entry price is unavailable or invalid")
    if position.direction == "BUY":
        if any(target <= quote for target in targets):
            raise ValueError("BUY targets must be above the fresh quote")
        if require_entry and any(target <= position.entry_price for target in targets):
            raise ValueError(f"BUY TP targets must be strictly above entry price {_fmt(position.entry_price)}")
    elif position.direction == "SELL":
        if any(target >= quote for target in targets):
            raise ValueError("SELL targets must be below the fresh quote")
        if require_entry and any(target >= position.entry_price for target in targets):
            raise ValueError(f"SELL TP targets must be strictly below entry price {_fmt(position.entry_price)}")
    else:
        raise ValueError("selected position side is invalid")


def _fmt(value: Decimal) -> str:
    return format(value, "f")


def _tp_quote_unavailable_text(error: PositionProviderUnavailable, *, stage: str) -> str:
    if "stale or future-dated" in str(error):
        if stage == "preview":
            return "TP preview unavailable: the latest MT5 quote is stale or future-dated. No changes were sent."
        return "TP confirmation unavailable: the latest MT5 quote is stale or future-dated. Nothing was sent. Request a fresh preview."
    if stage == "preview":
        return "TP preview unavailable: verified MT5 quote or broker data could not be read. No changes were sent."
    return "TP confirmation unavailable: verified MT5 quote or broker data could not be read. Nothing was sent. Request a fresh preview."


def _fmt_pct(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP).normalize(), "f")


def _settings_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("Edit split", callback_data="settings:edit"), InlineKeyboardButton("Reset to default", callback_data="settings:reset")]])


def _cancel_keyboard(data: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data=data)]])


def _plan_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("Confirm", callback_data=f"tp-ladder:confirm:{token}"), InlineKeyboardButton("Cancel", callback_data=f"tp-ladder:cancel-plan:{token}")]])


def _mode_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Batch assign tickets", callback_data="tp-ladder:batch")],
        [InlineKeyboardButton("Single-ticket ladder", callback_data="tp-ladder:single")],
        [InlineKeyboardButton("Cancel", callback_data="tp-ladder:cancel")],
    ])


def _side_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("BUY", callback_data="tp-ladder:side:BUY"),
        InlineKeyboardButton("SELL", callback_data="tp-ladder:side:SELL"),
    ], [InlineKeyboardButton("Cancel", callback_data="tp-ladder:cancel")]])


def _batch_plan_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("Confirm", callback_data=f"tp-ladder:confirm-batch:{token}"),
        InlineKeyboardButton("Cancel", callback_data=f"tp-ladder:cancel-batch:{token}"),
    ]])


def register_tp_ladder_handlers(application: Application, handler: TPLadderHandler) -> None:
    application.bot_data[HANDLER_KEY] = handler
    application.add_handler(CommandHandler("settings", _settings_command))
    application.add_handler(CommandHandler("tp", _tp_command))
    application.add_handler(CommandHandler("tp_single", _tp_single_command))
    application.add_handler(CallbackQueryHandler(_tp_callback, pattern=r"^(?:settings:|tp-ladder:).+$"))
    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & ~filters.Regex(r"^RISK$"),
            _tp_text,
        )
    )


async def _settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.application.bot_data[HANDLER_KEY].settings_command(update, context)


async def _tp_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.application.bot_data[HANDLER_KEY].tp_command(update, context)


async def _tp_single_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.application.bot_data[HANDLER_KEY].single_command(update, context)


async def _tp_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.application.bot_data[HANDLER_KEY].callback(update)


async def _tp_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.application.bot_data[HANDLER_KEY].text_message(update, context)
