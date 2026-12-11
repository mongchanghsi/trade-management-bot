"""Narrow, ticket-scoped MT5 write port for already-open positions.

This module intentionally exposes no generic request or order submission API.
The read provider remains separate; every operation reconstructs and validates
its request from a fresh exact-ticket snapshot.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Protocol

from .close_preview import TicketPlan, VolumeRules
from .config import AppConfig
from .close_recovery import CloseJournalError, CloseRecoveryJournal
from .models import PositionProviderUnavailable, PositionSnapshot
from .mt5_provider import MT5ReadBinding, WindowsMT5PositionProvider

LOGGER = logging.getLogger(__name__)


class MT5WriteBinding(MT5ReadBinding, Protocol):
    TRADE_ACTION_DEAL: int
    TRADE_ACTION_SLTP: int
    ORDER_TYPE_BUY: int
    ORDER_TYPE_SELL: int
    ORDER_FILLING_FOK: int
    ORDER_FILLING_IOC: int
    ORDER_FILLING_RETURN: int
    ORDER_TIME_GTC: int
    TRADE_RETCODE_DONE: int
    TRADE_RETCODE_DONE_PARTIAL: int
    DEAL_TYPE_BUY: int
    DEAL_TYPE_SELL: int
    DEAL_ENTRY_OUT: int
    SYMBOL_TRADE_EXECUTION_MARKET: int
    SYMBOL_FILLING_FOK: int
    SYMBOL_FILLING_IOC: int

    def symbol_info_tick(self, symbol: str) -> Any | None: ...
    def order_check(self, request: dict[str, Any]) -> Any | None: ...
    def order_send(self, request: dict[str, Any]) -> Any | None: ...
    def history_deals_get(self, *, ticket: int) -> Any | None: ...


@dataclass(frozen=True, slots=True)
class MT5WriteReceipt:
    kind: str
    closed_volume: Decimal | None
    value: Decimal | None
    reason: str
    remaining_volume: Decimal | None = None


class MT5TradeExecutor:
    """Only reduce a previewed ticket or update that ticket's SL/TP fields."""

    is_simulated = False

    def __init__(
        self,
        config: AppConfig,
        provider: WindowsMT5PositionProvider,
        binding: MT5WriteBinding | None = None,
        recovery_journal: CloseRecoveryJournal | None = None,
        *,
        clock=time.time,
        maximum_quote_age_seconds: Decimal = Decimal("5"),
        deviation_points: int = 20,
    ) -> None:
        if config.environment not in {"uat", "prod"}:
            raise ValueError("MT5 writes require the UAT or production environment")
        if config.mt5_expected_account_mode != "retail_hedging":
            raise ValueError("MT5 writes are disabled unless the verified account mode is retail_hedging")
        if config.environment == "prod" and not config.prod_writes_enabled:
            raise ValueError("production writes are disabled; explicit opt-in is required")
        if _execution_identity(config) != _execution_identity(provider.config):
            raise ValueError("MT5 provider identity does not match the executor environment")
        self.config = config
        self.provider = provider
        self._binding_obj = binding
        if recovery_journal is None:
            raise ValueError("real MT5 writes require the durable recovery journal")
        self.recovery_journal = recovery_journal
        self._clock = clock
        self._maximum_quote_age_seconds = maximum_quote_age_seconds
        self._deviation_points = deviation_points

    def volume_rules(self, symbol: str) -> VolumeRules:
        info = self._verified_symbol_info(symbol)
        return VolumeRules(
            symbol=symbol,
            minimum=_decimal_field(info, "volume_min"),
            maximum=_decimal_field(info, "volume_max"),
            step=_decimal_field(info, "volume_step"),
        )

    def validate_stop_context(self, symbol: str, direction: str, target: Decimal) -> str | None:
        return self._validate_protective_price(symbol, direction, target, kind="SL")

    def validate_take_profit_context(self, symbol: str, direction: str, target: Decimal) -> str | None:
        return self._validate_protective_price(symbol, direction, target, kind="TP")

    def _validate_protective_price(
        self, symbol: str, direction: str, target: Decimal, *, kind: str,
    ) -> str | None:
        info = self._verified_symbol_info(symbol)
        tick = self._verified_tick(symbol)
        tick_size = _decimal_field(info, "trade_tick_size")
        point = _decimal_field(info, "point")
        if not target.is_finite() or tick_size <= 0 or point <= 0 or target <= 0:
            return "broker tick or point specification is invalid"
        if target % tick_size != 0:
            return "price is not on the broker tick grid"
        bid, ask = _decimal_field(tick, "bid"), _decimal_field(tick, "ask")
        quote = bid if direction == "BUY" else ask
        stops = _decimal_field(info, "trade_stops_level") * point
        freeze = _decimal_field(info, "trade_freeze_level") * point
        if kind == "SL" and direction == "BUY":
            if target >= bid or bid - target < stops:
                return "target violates current BUY stop distance"
        elif kind == "SL" and direction == "SELL":
            if target <= ask or target - ask < stops:
                return "target violates current SELL stop distance"
        elif kind == "TP" and direction == "BUY":
            if target <= bid or target - bid < stops:
                return "target violates current BUY take-profit distance"
        elif kind == "TP" and direction == "SELL":
            if target >= ask or ask - target < stops:
                return "target violates current SELL take-profit distance"
        else:
            return "position side is invalid"
        if freeze > 0 and abs(quote - target) <= freeze:
            return "target is inside current broker freeze distance"
        return None

    def close_position(self, plan: TicketPlan, expected: PositionSnapshot, *, action_id: str) -> MT5WriteReceipt:
        """Close no more than the confirmed volume from the confirmed ticket."""
        current = self._fresh_ticket(expected.ticket)
        if not _same_identity(current, expected) or plan.ticket != current.ticket:
            return MT5WriteReceipt("rejected", None, None, "ticket changed after confirmation")
        if current.origin not in {"manual", "ea"} or plan.origin != current.origin:
            return MT5WriteReceipt("rejected", None, None, "position origin is ambiguous or differs from the approved ticket")
        if (
            plan.position_id != current.position_id
            or plan.symbol != current.symbol
            or plan.direction != current.direction
            or plan.volume != current.volume
            or plan.skip_reason is not None
        ):
            return MT5WriteReceipt("rejected", None, None, "approved close manifest does not match fresh ticket state")
        if plan.symbol != self.config.symbol or current.symbol != self.config.symbol:
            return MT5WriteReceipt("rejected", None, None, "exact configured symbol mismatch")
        if current.position_id is None:
            return MT5WriteReceipt("rejected", None, None, "stable MT5 position identifier is unavailable")
        volume = plan.planned_volume
        if volume is None or volume <= 0 or volume > current.volume:
            return MT5WriteReceipt("rejected", None, None, "close volume exceeds the existing position")
        rules = self.volume_rules(current.symbol)
        if volume < rules.minimum or volume > rules.maximum:
            return MT5WriteReceipt("rejected", None, None, "close volume violates broker min/max")
        if not _on_grid(current.volume, rules) or not _on_grid(volume, rules):
            return MT5WriteReceipt("rejected", None, None, "position or close volume is off the broker volume step")
        if volume < current.volume:
            remainder = current.volume - volume
            if remainder < rules.minimum or remainder > rules.maximum:
                return MT5WriteReceipt("rejected", None, None, "remainder violates broker volume limits")
            if not _on_grid(remainder, rules):
                return MT5WriteReceipt("rejected", None, None, "remainder is off the broker volume step")
        symbol = self._verified_symbol_info(current.symbol)
        tick = self._verified_tick(current.symbol)
        order_type = self._binding_value("ORDER_TYPE_SELL" if current.direction == "BUY" else "ORDER_TYPE_BUY")
        price = _decimal_field(tick, "bid" if current.direction == "BUY" else "ask")
        filling = self._filling_mode(symbol)
        request: dict[str, Any] = {
            "action": self._binding_value("TRADE_ACTION_DEAL"),
            "symbol": current.symbol,
            "position": current.ticket,
            "volume": float(volume),
            "type": order_type,
            "deviation": self._deviation_points,
            "type_filling": filling,
            "type_time": self._binding_value("ORDER_TIME_GTC"),
            "comment": "trade-manager confirmed position reduction",
        }
        execution_market = self._binding_value("SYMBOL_TRADE_EXECUTION_MARKET")
        if getattr(symbol, "trade_exemode", None) != execution_market:
            request["price"] = float(price)
        checked = self._checked_send(
            request,
            before_dispatch=lambda: self._revalidate_and_record_close_intent(action_id, plan, expected),
            final_check=lambda: self._assert_fresh_ticket(expected),
        )
        if isinstance(checked, MT5WriteReceipt):
            if checked.kind == "rejected":
                self._record_ticket(action_id, plan.ticket, "REJECTED", checked.reason)
            elif checked.kind == "uncertain":
                self._record_ticket(action_id, plan.ticket, "UNRESOLVED", checked.reason)
            return checked
        result = checked
        retcode = getattr(result, "retcode", None)
        done = self._binding_value("TRADE_RETCODE_DONE")
        partial = self._binding_value("TRADE_RETCODE_DONE_PARTIAL")
        if retcode not in {done, partial}:
            if not _is_definitive_rejection(retcode):
                receipt = MT5WriteReceipt("uncertain", None, None, f"nonterminal or unknown MT5 result (retcode {retcode})")
                self._record_ticket(action_id, plan.ticket, "UNRESOLVED", receipt.reason)
                return receipt
            receipt = MT5WriteReceipt("rejected", None, None, f"trade server rejected close (retcode {retcode})")
            unchanged = self._fresh_ticket_or_none(current.ticket)
            if unchanged is not None and _same_identity(unchanged, current):
                self._record_ticket(action_id, plan.ticket, "REJECTED", receipt.reason + "; fresh state unchanged")
            else:
                receipt = MT5WriteReceipt("uncertain", None, None, receipt.reason + "; fresh state changed or unavailable")
                self._record_ticket(action_id, plan.ticket, "UNRESOLVED", receipt.reason)
            return receipt
        order_ticket = _strict_positive_int(getattr(result, "order", None))
        if order_ticket is None:
            receipt = MT5WriteReceipt("uncertain", None, None, "close response has no correlatable order ticket")
            self._record_ticket(action_id, plan.ticket, "UNRESOLVED", receipt.reason)
            return receipt
        try:
            deals = self._get_binding().history_deals_get(ticket=order_ticket)
        except Exception:
            deals = None
        if deals is None:
            receipt = MT5WriteReceipt("uncertain", None, None, "correlated close deal history is unavailable")
            self._record_ticket(action_id, plan.ticket, "UNRESOLVED", receipt.reason)
            return receipt
        actual = self._correlated_closed_volume(deals, current, order_ticket)
        if actual is None or actual <= 0 or actual > volume:
            receipt = MT5WriteReceipt("uncertain", None, None, "close deal evidence does not match the approved ticket and volume")
            self._record_ticket(action_id, plan.ticket, "UNRESOLVED", receipt.reason)
            return receipt
        after = self._fresh_ticket_or_none(current.ticket)
        observed = current.volume - (after.volume if after else Decimal("0"))
        rules = self.volume_rules(current.symbol)
        tolerance = rules.step / Decimal("1000000")
        if abs(observed - actual) > tolerance:
            receipt = MT5WriteReceipt("uncertain", actual, None, "fresh position change disagrees with correlated deal volume")
            self._record_ticket(action_id, plan.ticket, "UNRESOLVED", receipt.reason, actual)
            return receipt
        kind = "verified" if actual == volume else "partial"
        remaining = after.volume if after is not None else Decimal("0")
        receipt = MT5WriteReceipt(
            kind, actual, None, "correlated close deal and fresh position state verified", remaining,
        )
        self._record_ticket(action_id, plan.ticket, "VERIFIED" if kind == "verified" else "PARTIAL", receipt.reason, actual)
        return receipt

    def modify_sl(self, expected: PositionSnapshot, target: Decimal, *, action_id: str) -> MT5WriteReceipt:
        return self._modify_sltp(expected, sl=target, tp=expected.take_profit, label="SL", action_id=action_id)

    def modify_tp(self, expected: PositionSnapshot, target: Decimal, *, action_id: str) -> MT5WriteReceipt:
        return self._modify_sltp(expected, sl=expected.stop_loss, tp=target, label="TP", action_id=action_id)

    def _modify_sltp(
        self, expected: PositionSnapshot, *, sl: Decimal | None, tp: Decimal | None, label: str,
        action_id: str,
    ) -> MT5WriteReceipt:
        current = self._fresh_ticket(expected.ticket)
        if not _same_identity(current, expected):
            return MT5WriteReceipt("rejected", None, None, "ticket changed after confirmation")
        if current.origin not in {"manual", "ea"}:
            return MT5WriteReceipt("rejected", None, None, "position origin cannot be verified")
        target = sl if label == "SL" else tp
        if target is None or not target.is_finite() or target <= 0:
            return MT5WriteReceipt("rejected", None, None, f"{label} target is invalid")
        validation = (
            self.validate_stop_context(current.symbol, current.direction, target)
            if label == "SL"
            else self.validate_take_profit_context(current.symbol, current.direction, target)
        )
        if validation:
            return MT5WriteReceipt("rejected", None, None, validation)
        if label == "SL" and current.stop_loss is not None and (
            (current.direction == "BUY" and target < current.stop_loss)
            or (current.direction == "SELL" and target > current.stop_loss)
        ):
            return MT5WriteReceipt("rejected", None, None, "requested SL would loosen the existing stop")
        request = {
            "action": self._binding_value("TRADE_ACTION_SLTP"),
            "symbol": current.symbol,
            "position": current.ticket,
            "sl": float(sl or Decimal("0")),
            "tp": float(tp or Decimal("0")),
        }
        result = self._checked_send(
            request,
            before_dispatch=lambda: self._revalidate_and_record_protection_intent(
                action_id, current, target, label,
            ),
            final_check=lambda: self._assert_fresh_ticket(current),
        )
        if isinstance(result, MT5WriteReceipt):
            if result.kind == "rejected":
                self._record_protection(action_id, current.ticket, "REJECTED", result.reason)
            elif result.kind == "uncertain":
                self._record_protection(action_id, current.ticket, "UNRESOLVED", result.reason)
            return result
        if getattr(result, "retcode", None) != self._binding_value("TRADE_RETCODE_DONE"):
            retcode = getattr(result, "retcode", None)
            if not _is_definitive_rejection(retcode):
                receipt = MT5WriteReceipt("uncertain", None, None, f"nonterminal or unknown {label} result (retcode {retcode})")
                self._record_protection(action_id, current.ticket, "UNRESOLVED", receipt.reason)
                return receipt
            receipt = MT5WriteReceipt("rejected", None, None, f"trade server rejected {label} update (retcode {retcode})")
            unchanged = self._fresh_ticket_or_none(current.ticket)
            if unchanged is not None and _same_identity(unchanged, current):
                self._record_protection(action_id, current.ticket, "REJECTED", receipt.reason + "; fresh state unchanged")
            else:
                receipt = MT5WriteReceipt("uncertain", None, None, receipt.reason + "; fresh state changed or unavailable")
                self._record_protection(action_id, current.ticket, "UNRESOLVED", receipt.reason)
            return receipt
        after = self._fresh_ticket_or_none(current.ticket)
        if after is None or not _same_trade_identity(after, current) or after.stop_loss != sl or after.take_profit != tp:
            receipt = MT5WriteReceipt("uncertain", None, target, f"fresh position did not verify the {label} update")
            self._record_be(action_id, current.ticket, "UNRESOLVED", receipt.reason)
            return receipt
        receipt = MT5WriteReceipt("verified", None, target, f"fresh position verified {label}; other protection preserved")
        self._record_protection(
            action_id, current.ticket, "VERIFIED", receipt.reason,
            stop_loss=after.stop_loss, take_profit=after.take_profit,
        )
        return receipt

    def _checked_send(
        self, request: dict[str, Any], *, before_dispatch: Callable[[], None],
        final_check: Callable[[], None],
    ) -> Any | MT5WriteReceipt:
        binding = self._get_binding()
        try:
            self.provider._verify_identity(self.provider._read_identity())
            checked = binding.order_check(request)
        except Exception:
            return MT5WriteReceipt("rejected", None, None, "account identity or order preflight is unavailable")
        if checked is None or getattr(checked, "retcode", None) != 0:
            return MT5WriteReceipt("rejected", None, None, "MT5 order preflight rejected or unavailable")
        try:
            before_dispatch()
        except CloseJournalError:
            return MT5WriteReceipt("rejected", None, None, "durable write intent could not be recorded; no request was sent")
        try:
            self.provider._verify_identity(self.provider._read_identity())
            final_check()
        except Exception:
            return MT5WriteReceipt("rejected", None, None, "account or position changed after journal intent; no request was sent")
        try:
            result = binding.order_send(request)
        except Exception:
            return MT5WriteReceipt("uncertain", None, None, "MT5 response was lost after dispatch; reconciliation required")
        if result is None:
            return MT5WriteReceipt("uncertain", None, None, "MT5 returned no result after dispatch; reconciliation required")
        try:
            self.provider._verify_identity(self.provider._read_identity())
        except Exception:
            return MT5WriteReceipt("uncertain", None, None, "account identity changed after dispatch; reconciliation required")
        return result

    def _revalidate_and_record_close_intent(
        self, action_id: str, plan: TicketPlan, expected: PositionSnapshot,
    ) -> None:
        current = self._fresh_ticket(expected.ticket)
        if not _same_identity(current, expected) or current.volume != plan.volume:
            raise CloseJournalError("position changed immediately before dispatch")
        self.recovery_journal.begin_dispatch(action_id, plan.ticket)

    def _assert_fresh_ticket(self, expected: PositionSnapshot) -> None:
        current = self._fresh_ticket(expected.ticket)
        if not _same_identity(current, expected):
            raise PositionProviderUnavailable("position changed after journal intent")

    def _revalidate_and_record_protection_intent(
        self, action_id: str, expected: PositionSnapshot, target: Decimal, label: str,
    ) -> None:
        current = self._fresh_ticket(expected.ticket)
        if not _same_identity(current, expected):
            raise CloseJournalError("position changed immediately before dispatch")
        if label == "SL":
            self.recovery_journal.begin_be_dispatch(action_id, current.ticket, target)
        else:
            self.recovery_journal.begin_protection_dispatch(
                action_id, current.ticket, kind="TP", target=target,
            )

    def _record_ticket(
        self, action_id: str, ticket: int, state: str, evidence: str,
        closed_volume: Decimal | None = None,
    ) -> None:
        try:
            self.recovery_journal.record_ticket(
                action_id, ticket, state=state, evidence=evidence,
                verified_closed_volume=closed_volume,
            )
        except CloseJournalError as error:
            raise PositionProviderUnavailable("close outcome could not be durably recorded") from error

    def _record_be(
        self, action_id: str, ticket: int, state: str, evidence: str,
        stop_loss: Decimal | None = None,
    ) -> None:
        try:
            self.recovery_journal.record_be(
                action_id, ticket, state=state, evidence=evidence,
                verified_stop_loss=stop_loss,
            )
        except CloseJournalError as error:
            raise PositionProviderUnavailable("protective-level outcome could not be durably recorded") from error

    def _record_protection(
        self, action_id: str, ticket: int, state: str, evidence: str,
        *, stop_loss: Decimal | None = None, take_profit: Decimal | None = None,
    ) -> None:
        try:
            self.recovery_journal.record_be(
                action_id, ticket, state=state, evidence=evidence,
                verified_stop_loss=stop_loss, verified_take_profit=take_profit,
            )
        except CloseJournalError as error:
            raise PositionProviderUnavailable("protective-level outcome could not be durably recorded") from error

    def _fresh_ticket(self, ticket: int) -> PositionSnapshot:
        matches = tuple(p for p in self.provider.read_positions(self.config.symbol) if p.ticket == ticket and p.symbol == self.config.symbol)
        if len(matches) != 1:
            raise PositionProviderUnavailable("confirmed position ticket is missing or ambiguous")
        return matches[0]

    def _fresh_ticket_or_none(self, ticket: int) -> PositionSnapshot | None:
        matches = tuple(p for p in self.provider.read_positions(self.config.symbol) if p.ticket == ticket and p.symbol == self.config.symbol)
        if len(matches) > 1:
            return None
        return matches[0] if matches else None

    def _verified_symbol_info(self, symbol: str) -> Any:
        if symbol != self.config.symbol:
            raise PositionProviderUnavailable("symbol does not match configured symbol")
        self.provider._verify_identity(self.provider._read_identity())
        info = self._get_binding().symbol_info(symbol)
        if info is None or getattr(info, "name", None) != symbol:
            raise PositionProviderUnavailable("exact symbol specification is unavailable")
        self.provider._verify_identity(self.provider._read_identity())
        return info

    def _verified_tick(self, symbol: str) -> Any:
        self.provider._verify_identity(self.provider._read_identity())
        tick = self._get_binding().symbol_info_tick(symbol)
        if tick is None:
            raise PositionProviderUnavailable("current symbol quote is unavailable")
        # MetaTrader's MqlTick.time is Unix epoch seconds in UTC and time_msc
        # is the corresponding milliseconds field. Prefer milliseconds to
        # retain subsecond precision; the executor clock is epoch seconds.
        timestamp_seconds = _optional_finite_decimal(getattr(tick, "time", None))
        timestamp_milliseconds = _optional_finite_decimal(getattr(tick, "time_msc", None))
        if timestamp_milliseconds is not None and timestamp_milliseconds > 0:
            effective_timestamp = timestamp_milliseconds / Decimal("1000")
        elif timestamp_seconds is not None:
            effective_timestamp = timestamp_seconds
        else:
            raise PositionProviderUnavailable("quote timestamp is unavailable")
        now = Decimal(str(self._clock()))
        if not now.is_finite():
            raise PositionProviderUnavailable("current UTC clock is unavailable")
        age = now - effective_timestamp
        if age < 0 or age > self._maximum_quote_age_seconds:
            try:
                tick_utc = datetime.fromtimestamp(float(effective_timestamp), timezone.utc).isoformat()
                current_utc = datetime.fromtimestamp(float(now), timezone.utc).isoformat()
            except (OverflowError, OSError, ValueError):
                tick_utc = "unrepresentable"
                current_utc = "unrepresentable"
            LOGGER.warning(
                "event=mt5_quote_freshness_rejected tick_time_seconds=%s tick_time_msc=%s "
                "effective_tick_epoch_seconds=%s tick_utc=%s current_utc=%s "
                "quote_age_seconds=%s freshness_limit_seconds=%s",
                timestamp_seconds, timestamp_milliseconds, effective_timestamp, tick_utc, current_utc,
                age, self._maximum_quote_age_seconds,
            )
            raise PositionProviderUnavailable("symbol quote is stale or future-dated")
        bid, ask = _decimal_field(tick, "bid"), _decimal_field(tick, "ask")
        if bid <= 0 or ask <= 0:
            raise PositionProviderUnavailable("current bid/ask is invalid")
        if ask < bid:
            raise PositionProviderUnavailable("current bid/ask is crossed")
        self.provider._verify_identity(self.provider._read_identity())
        return tick

    def _filling_mode(self, symbol_info: Any) -> int:
        binding = self._get_binding()
        mode = int(getattr(symbol_info, "filling_mode", -1))
        if mode & binding.SYMBOL_FILLING_FOK:
            return binding.ORDER_FILLING_FOK
        if mode & binding.SYMBOL_FILLING_IOC:
            return binding.ORDER_FILLING_IOC
        if getattr(symbol_info, "trade_exemode", None) != binding.SYMBOL_TRADE_EXECUTION_MARKET:
            return binding.ORDER_FILLING_RETURN
        raise PositionProviderUnavailable("broker exposes no supported market fill policy")

    def _correlated_closed_volume(self, deals: Any, expected: PositionSnapshot, order_ticket: int) -> Decimal | None:
        binding = self._get_binding()
        total = Decimal("0")
        found = False
        for deal in deals:
            if (
                getattr(deal, "order", None) != order_ticket
                or getattr(deal, "symbol", None) != expected.symbol
                or getattr(deal, "position_id", None) != expected.position_id
                or getattr(deal, "entry", None) != binding.DEAL_ENTRY_OUT
            ):
                continue
            deal_type = getattr(deal, "type", None)
            expected_type = binding.DEAL_TYPE_SELL if expected.direction == "BUY" else binding.DEAL_TYPE_BUY
            if deal_type != expected_type:
                return None
            try:
                volume = Decimal(str(deal.volume))
            except (AttributeError, ArithmeticError, ValueError):
                return None
            if not volume.is_finite() or volume <= 0:
                return None
            total += volume
            found = True
        return total if found else None

    def _get_binding(self) -> MT5WriteBinding:
        if self._binding_obj is None:
            self._binding_obj = self.provider._get_binding()  # type: ignore[assignment]
        return self._binding_obj

    def _binding_value(self, name: str) -> int:
        return int(getattr(self._get_binding(), name))


def _decimal_field(record: Any, name: str) -> Decimal:
    value = Decimal(str(getattr(record, name)))
    if not value.is_finite():
        raise PositionProviderUnavailable(f"MT5 {name} is invalid")
    return value


def _optional_finite_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except Exception:
        return None
    return parsed if parsed.is_finite() else None


def _strict_positive_int(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed > 0 and parsed == value else None


def _execution_identity(config: AppConfig) -> tuple[object, ...]:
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
        config.mt5_portable,
        config.prod_writes_enabled,
    )


def _same_identity(left: PositionSnapshot, right: PositionSnapshot) -> bool:
    return (
        left.ticket == right.ticket
        and left.position_id == right.position_id
        and left.symbol == right.symbol
        and left.direction == right.direction
        and left.origin == right.origin
        and left.volume == right.volume
        and left.entry_price == right.entry_price
        and left.stop_loss == right.stop_loss
        and left.take_profit == right.take_profit
    )


def _same_trade_identity(left: PositionSnapshot, right: PositionSnapshot) -> bool:
    return (
        left.ticket == right.ticket
        and left.position_id == right.position_id
        and left.symbol == right.symbol
        and left.direction == right.direction
        and left.origin == right.origin
        and left.volume == right.volume
        and left.entry_price == right.entry_price
    )


def _on_grid(volume: Decimal, rules: VolumeRules) -> bool:
    return (volume - rules.grid_origin) / rules.step == ((volume - rules.grid_origin) / rules.step).to_integral_value()


def _is_definitive_rejection(retcode: Any) -> bool:
    """Only known terminal error retcodes are safe to classify as rejected."""
    try:
        code = int(retcode)
    except (TypeError, ValueError, OverflowError):
        return False
    return code in {
        10004,  # REQUOTE
        10006,  # REJECT
        10007,  # CANCEL
        10011,  # ERROR
        10013,  # INVALID
        10014,  # INVALID_VOLUME
        10015,  # INVALID_PRICE
        10016,  # INVALID_STOPS
        10017,  # TRADE_DISABLED
        10018,  # MARKET_CLOSED
        10019,  # NO_MONEY
        10020,  # PRICE_CHANGED
        10021,  # PRICE_OFF
        10022,  # INVALID_EXPIRATION
        10023,  # ORDER_CHANGED
        10024,  # TOO_MANY_REQUESTS
        10025,  # NO_CHANGES
        10026,  # SERVER_DISABLES_AT
        10027,  # CLIENT_DISABLES_AT
        10028,  # LOCKED
        10029,  # FROZEN
        10030,  # INVALID_FILL
        10032,  # ONLY_REAL
        10033,  # LIMIT_ORDERS
        10034,  # LIMIT_VOLUME
        10035,  # INVALID_ORDER
        10036,  # POSITION_CLOSED
        10038,  # INVALID_CLOSE_VOLUME
        10039,  # CLOSE_ORDER_EXIST
        10040,  # LIMIT_POSITIONS
        10041,  # REJECT_CANCEL
        10042,  # LONG_ONLY
        10043,  # SHORT_ONLY
        10044,  # CLOSE_ONLY
        10045,  # FIFO_CLOSE
        10046,  # HEDGE_PROHIBITED
    }
