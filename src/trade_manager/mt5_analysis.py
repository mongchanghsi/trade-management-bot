"""Read-only broker analysis inputs for UAT and production estimates.

This adapter deliberately has no trade-request methods. Its estimates use
MetaTrader's account-currency price P/L calculation and explicitly retain the
limitations of the fields available on an open position.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from .models import PositionProviderUnavailable, PositionSnapshot
from .mt5_provider import WindowsMT5PositionProvider


class MT5AnalysisUnavailable(Exception):
    """A required fresh, identity-bound broker analysis input is unavailable."""


@dataclass(frozen=True, slots=True)
class BrokerAnalysisSnapshot:
    """One identity-checked read for a configured symbol and account."""

    symbol: str
    positions: tuple[PositionSnapshot, ...]
    bid: Decimal
    ask: Decimal
    quote_time: Decimal
    quote_age_seconds: Decimal
    tick_size: Decimal
    account_currency: str
    equity: Decimal
    used_margin: Decimal
    free_margin: Decimal | None
    margin_level: Decimal | None
    margin_call_mode: str
    margin_call_level: Decimal
    margin_stopout_level: Decimal | None
    other_position_count: int
    active_order_count: int

    @property
    def risk_unavailable_reason(self) -> str | None:
        if self.other_position_count:
            return "the account has open positions outside the configured symbol"
        if self.active_order_count:
            return "the account has active pending orders that affect margin"
        return (
            "future used margin for this position basket cannot be projected from the current account snapshot"
        )


@dataclass(frozen=True, slots=True)
class BrokerPositionPnl:
    """Broker price P/L plus the explicitly observed current swap."""

    price_pnl: Decimal
    swap: Decimal | None
    commission: None
    account_currency: str

    @property
    def total_with_known_costs(self) -> Decimal | None:
        if self.swap is None:
            return None
        return self.price_pnl + self.swap

    @property
    def costs_note(self) -> str:
        if self.swap is None:
            return "swap unavailable; commission and fees are not included"
        return "includes current swap; commission and fees are not included"


class MT5BrokerAnalysis:
    """Fetch fresh exact-symbol/account inputs through a verified MT5 provider."""

    def __init__(
        self,
        provider: WindowsMT5PositionProvider,
        *,
        clock=time.time,
        maximum_quote_age_seconds: Decimal = Decimal("5"),
    ) -> None:
        if not isinstance(maximum_quote_age_seconds, Decimal) or not maximum_quote_age_seconds.is_finite() or maximum_quote_age_seconds <= 0:
            raise ValueError("maximum quote age must be a positive finite Decimal")
        self.provider = provider
        self._clock = clock
        self._maximum_quote_age_seconds = maximum_quote_age_seconds

    def read_snapshot(self) -> BrokerAnalysisSnapshot:
        """Read current symbol positions and account exposure, failing closed."""

        provider = self.provider
        try:
            binding = self._binding()
            if not provider._connected:
                provider.connect()
            before = provider._read_identity()
            provider._verify_identity(before)

            account = binding.account_info()
            raw_positions = binding.positions_get()
            raw_orders = binding.orders_get()
            symbol_info = binding.symbol_info(provider.config.symbol)
            tick = binding.symbol_info_tick(provider.config.symbol)
            if account is None:
                raise MT5AnalysisUnavailable("MT5 account analysis fields are unavailable")
            if raw_positions is None:
                raise MT5AnalysisUnavailable("account-wide MT5 position read failed")
            if raw_orders is None:
                raise MT5AnalysisUnavailable("account-wide MT5 active-order read failed")
            if symbol_info is None or getattr(symbol_info, "name", None) != provider.config.symbol:
                raise MT5AnalysisUnavailable("exact configured symbol specification is unavailable")
            if tick is None:
                raise MT5AnalysisUnavailable("current configured-symbol quote is unavailable")

            exact_raw = tuple(
                item for item in raw_positions
                if getattr(item, "symbol", None) == provider.config.symbol
            )
            others = tuple(
                item for item in raw_positions
                if getattr(item, "symbol", None) != provider.config.symbol
            )
            positions = tuple(provider._map_position(item) for item in exact_raw)

            currency = getattr(account, "currency", None)
            if not isinstance(currency, str) or not currency.strip():
                raise MT5AnalysisUnavailable("account currency is unavailable")
            equity = _decimal_field(account, "equity")
            used_margin = _decimal_field(account, "margin")
            if equity < 0 or used_margin < 0:
                raise MT5AnalysisUnavailable("account equity or used margin is invalid")

            binding = self._binding()
            mode_raw = _strict_int_field(account, "margin_so_mode")
            call_level = _decimal_field(account, "margin_so_call")
            stopout_level = _optional_decimal_field(account, "margin_so_so")
            free_margin = _optional_decimal_field(account, "margin_free")
            margin_level = _optional_decimal_field(account, "margin_level")
            if mode_raw == getattr(binding, "ACCOUNT_STOPOUT_MODE_PERCENT", object()):
                margin_call_mode = "percent"
            elif mode_raw == getattr(binding, "ACCOUNT_STOPOUT_MODE_MONEY", object()):
                margin_call_mode = "money"
            else:
                margin_call_mode = "unsupported"
            if not call_level.is_finite() or call_level < 0:
                raise MT5AnalysisUnavailable("broker margin-call level is invalid")

            bid = _decimal_field(tick, "bid")
            ask = _decimal_field(tick, "ask")
            if bid <= 0 or ask <= 0 or ask < bid:
                raise MT5AnalysisUnavailable("current bid/ask quote is invalid")
            tick_size = _decimal_field(symbol_info, "trade_tick_size")
            if tick_size <= 0:
                raise MT5AnalysisUnavailable("broker price tick size is invalid")
            quote_time = _quote_timestamp(tick)
            age = Decimal(str(self._clock())) - quote_time
            if age < 0:
                raise MT5AnalysisUnavailable("quote timestamp is future-dated")
            if age > self._maximum_quote_age_seconds:
                raise MT5AnalysisUnavailable("quote is stale for broker analysis")

            after = provider._read_identity()
            provider._verify_identity(after)
            if before != after:
                raise MT5AnalysisUnavailable("MT5 terminal or account changed during broker analysis read")
            return BrokerAnalysisSnapshot(
                symbol=provider.config.symbol,
                positions=positions,
                bid=bid,
                ask=ask,
                quote_time=quote_time,
                quote_age_seconds=age,
                tick_size=tick_size,
                account_currency=currency.strip(),
                equity=equity,
                used_margin=used_margin,
                free_margin=free_margin,
                margin_level=margin_level,
                margin_call_mode=margin_call_mode,
                margin_call_level=call_level,
                margin_stopout_level=stopout_level,
                other_position_count=len(others),
                active_order_count=len(raw_orders),
            )
        except MT5AnalysisUnavailable:
            provider.disconnect()
            raise
        except PositionProviderUnavailable as error:
            provider.disconnect()
            raise MT5AnalysisUnavailable(str(error)) from error
        except Exception as error:
            provider.disconnect()
            raise MT5AnalysisUnavailable("a required verified MT5 analysis read failed") from error

    def estimate_position_pnl(
        self,
        position: PositionSnapshot,
        close_price: Decimal,
    ) -> BrokerPositionPnl:
        """Estimate one position's account-currency price P/L at a close quote.

        MetaTrader's order_calc_profit does not provide commission/fee
        allocation. The result therefore exposes commission as unavailable and
        adds only swap that is present on the fresh position snapshot.
        """

        provider = self.provider
        if position.symbol != provider.config.symbol:
            raise MT5AnalysisUnavailable("position symbol does not match the configured symbol")
        if position.direction not in {"BUY", "SELL"}:
            raise MT5AnalysisUnavailable("position direction is unsupported")
        if not close_price.is_finite() or close_price <= 0:
            raise MT5AnalysisUnavailable("candidate close price is invalid")
        try:
            binding = self._binding()
            before = provider._read_identity()
            provider._verify_identity(before)
            action = binding.ORDER_TYPE_BUY if position.direction == "BUY" else binding.ORDER_TYPE_SELL
            result = binding.order_calc_profit(
                action,
                position.symbol,
                float(position.volume),
                float(position.entry_price),
                float(close_price),
            )
            if result is None:
                raise MT5AnalysisUnavailable("broker profit calculation returned no result")
            price_pnl = _decimal(result)
            after = provider._read_identity()
            provider._verify_identity(after)
            if before != after:
                raise MT5AnalysisUnavailable("MT5 terminal or account changed during profit calculation")
            account = binding.account_info()
            currency = getattr(account, "currency", None) if account is not None else None
            if not isinstance(currency, str) or not currency.strip():
                raise MT5AnalysisUnavailable("account currency is unavailable")
            final = provider._read_identity()
            provider._verify_identity(final)
            if before != final:
                raise MT5AnalysisUnavailable("MT5 terminal or account changed during profit calculation")
            return BrokerPositionPnl(
                price_pnl=price_pnl,
                swap=position.swap,
                commission=None,
                account_currency=currency.strip(),
            )
        except MT5AnalysisUnavailable:
            raise
        except PositionProviderUnavailable as error:
            raise MT5AnalysisUnavailable(str(error)) from error
        except Exception as error:
            raise MT5AnalysisUnavailable("broker profit calculation could not be completed") from error

    def _binding(self) -> Any:
        provider = self.provider
        if not provider._connected:
            provider.connect()
        return provider._get_binding()


def _decimal(value: object) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as error:
        raise MT5AnalysisUnavailable("a numeric broker analysis input is invalid") from error
    if not result.is_finite():
        raise MT5AnalysisUnavailable("a numeric broker analysis input is non-finite")
    return result


def _decimal_field(record: Any, field: str) -> Decimal:
    try:
        value = getattr(record, field)
    except AttributeError as error:
        raise MT5AnalysisUnavailable(f"MT5 {field} is unavailable") from error
    return _decimal(value)


def _optional_decimal_field(record: Any, field: str) -> Decimal | None:
    value = getattr(record, field, None)
    if value is None:
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() else None


def _strict_int_field(record: Any, field: str) -> int:
    value = getattr(record, field, None)
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise MT5AnalysisUnavailable(f"MT5 {field} is unavailable") from error
    if isinstance(value, bool) or result != value:
        raise MT5AnalysisUnavailable(f"MT5 {field} is invalid")
    return result


def _quote_timestamp(tick: Any) -> Decimal:
    # Prefer millisecond precision when MetaTrader supplies it; retain its
    # documented second timestamp as a compatibility fallback.
    value = getattr(tick, "time_msc", None)
    if value not in {None, 0}:
        return _decimal(value) / Decimal("1000")
    value = getattr(tick, "time", None)
    if value in {None, 0}:
        raise MT5AnalysisUnavailable("quote timestamp is unavailable")
    return _decimal(value)
