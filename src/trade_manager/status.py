"""Authorized immediate read-only STATUS handler and presentation."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from decimal import Decimal

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

from .auth import authorized_private
from .config import AppConfig
from .models import PositionProvider, PositionProviderUnavailable, PositionSnapshot

STATUS_HANDLER_KEY = "status_handler"
CALLBACK_PREFIX = "status:"
LOGGER = logging.getLogger(__name__)
TELEGRAM_TEXT_LIMIT = 3900
ACTION_BUTTON_ROWS = (
    (("CLOSE ALL", "close_all"), ("CLOSE 1/3", "close_third"), ("CLOSE 1/2", "close_half")),
    (("BE NOW", "be_now"), ("BASKET BE", "basket_be")),
    (("30% + BE", "close_30_be"), ("50% + BE", "close_half_be")),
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
    ) -> None:
        self.config = config
        self.provider = provider
        self.action_buttons_enabled = action_buttons_enabled
        self.available_actions = available_actions or frozenset()

    async def command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        user = update.effective_user
        chat = update.effective_chat
        if message is None or user is None or chat is None:
            return
        if not self._authorized_private(user.id, chat.type):
            LOGGER.warning("event=status_rejected reason=unauthorized")
            await message.reply_text("This command is available only to the authorized user in a private chat.")
            return
        if context.args:
            LOGGER.info("event=status_rejected reason=invalid_command actor_id=%s environment=%s", user.id, self.config.environment)
            await message.reply_text("Usage: /status")
            return

        LOGGER.info("event=status_requested actor_id=%s environment=%s", user.id, self.config.environment)
        await self._read_and_reply(message, self.config.symbol)

    async def start_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        message = update.effective_message
        user = update.effective_user
        chat = update.effective_chat
        if message is None or user is None or chat is None:
            return
        if not self._authorized_private(user.id, chat.type):
            await message.reply_text("This command is available only to the authorized user in a private chat.")
            return
        if (
            not self.action_buttons_enabled
        ):
            await message.reply_text("Position Actions are unavailable in this environment.")
            return
        await message.reply_text(
            ("SIMULATED · " if self.provider.is_simulated else "")
            + "Position Actions\nChoose an action to build a fresh preview.",
            reply_markup=_action_keyboard(self.available_actions),
        )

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
            await self._reply(target, self._unavailable_text(symbol))
            return
        except Exception:
            # Do not leak provider exception details or position data to logs/chat.
            LOGGER.error("event=status_result outcome=unavailable environment=%s", self.config.environment)
            await self._reply(target, self._unavailable_text(symbol))
            return

        matching = tuple(position for position in positions if position.symbol == symbol)
        LOGGER.info(
            "event=status_result outcome=%s environment=%s",
            "positions" if matching else "empty",
            self.config.environment,
        )
        await self._reply(target, self._format_positions(symbol, matching))

    def _authorized_private(self, user_id: int, chat_type: str) -> bool:
        return authorized_private(self.config, user_id, chat_type)

    async def _reply(
        self,
        target: object,
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        message = getattr(target, "message", target)
        if message is not None:
            chunks = _split_message(text)
            for index, chunk in enumerate(chunks):
                kwargs = {"reply_markup": reply_markup} if index == len(chunks) - 1 and reply_markup else {}
                await message.reply_text(chunk, **kwargs)

    def _unavailable_text(self, symbol: str) -> str:
        prefix = "SIMULATED · " if self.provider.is_simulated else ""
        return f"{prefix}{symbol}\nPositions are unavailable because the provider could not be reached."

    def _format_positions(
        self,
        symbol: str,
        positions: Sequence[PositionSnapshot],
    ) -> str:
        prefix = "SIMULATED · " if self.provider.is_simulated else ""
        if not positions:
            return f"{prefix}{symbol} · 0 positions\nNo open positions."
        count_label = "position" if len(positions) == 1 else "positions"
        header = f"{prefix}{symbol} · {len(positions)} {count_label}"
        blocks: list[str] = []
        for position in positions:
            blocks.append(
                "\n".join((
                    f"{position.direction} · {_display(position.volume)} lots",
                    f"Entry: {_display(position.entry_price)}",
                    f"SL: {_display(position.stop_loss)} · TP: {_display(position.take_profit)}",
                    f"P/L: {_display(position.floating_pl)}",
                ))
            )
        return f"{header}\n\n" + "\n\n".join(blocks)


def _display(value: Decimal | None) -> str:
    return "Unavailable" if value is None else format(value, "f")


def _action_keyboard(available: frozenset[str]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(label, callback_data=f"status-action:{action}")
         for label, action in row if action in available]
        for row in ACTION_BUTTON_ROWS
    ]
    return InlineKeyboardMarkup([row for row in rows if row])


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


async def _status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    handler: StatusHandler = context.application.bot_data[STATUS_HANDLER_KEY]
    await handler.command(update, context)


async def _start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    handler: StatusHandler = context.application.bot_data[STATUS_HANDLER_KEY]
    await handler.start_command(update, context)


async def _status_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    handler: StatusHandler = context.application.bot_data[STATUS_HANDLER_KEY]
    await handler.callback(update, context)

