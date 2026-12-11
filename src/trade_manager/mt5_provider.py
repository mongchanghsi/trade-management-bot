"""Narrow, read-only MetaTrader 5 provider for Windows UAT/production STATUS."""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol, Sequence

from .config import AppConfig
from .models import PositionProviderUnavailable, PositionSnapshot

class MT5ReadBinding(Protocol):
    """The only MetaTrader5 module surface this provider is permitted to call."""

    __version__: str
    ACCOUNT_TRADE_MODE_DEMO: int
    ACCOUNT_TRADE_MODE_REAL: int
    ACCOUNT_MARGIN_MODE_RETAIL_HEDGING: int
    ACCOUNT_MARGIN_MODE_RETAIL_NETTING: int
    ACCOUNT_MARGIN_MODE_EXCHANGE: int
    POSITION_TYPE_BUY: int
    POSITION_TYPE_SELL: int

    def initialize(self, path: str, *, login: int, server: str, timeout: int, portable: bool) -> bool: ...
    def shutdown(self) -> None: ...
    def terminal_info(self) -> Any | None: ...
    def account_info(self) -> Any | None: ...
    def version(self) -> tuple[int, int, str] | None: ...
    def symbol_info(self, symbol: str) -> Any | None: ...
    def positions_get(self, *, symbol: str) -> Sequence[Any] | None: ...


@dataclass(frozen=True, slots=True)
class _BindingIdentity:
    terminal_path: str
    data_path: str
    login: int
    server: str
    trade_mode: int
    margin_mode: int
    terminal_build: int


class WindowsMT5PositionProvider:
    """Read fresh positions only when terminal, account and symbol identity match."""

    is_simulated = False

    def __init__(self, config: AppConfig, binding: MT5ReadBinding | None = None) -> None:
        required = (
            config.mt5_terminal_exe,
            config.mt5_expected_data_path,
            config.mt5_expected_login,
            config.mt5_expected_server,
            config.mt5_expected_account_mode,
            config.mt5_expected_terminal_build,
        )
        if any(value is None for value in required):
            raise ValueError("All expected MT5 identity settings are required")
        if config.environment not in {"uat", "prod"} or config.symbol.startswith("MOCK_"):
            raise ValueError("The MT5 provider requires UAT/prod and a configured broker symbol")
        self.config = config
        self._binding = binding
        self._connected = False

    def connect(self) -> None:
        """Initialize the explicitly configured terminal and fail closed on mismatch."""

        binding = self._get_binding()
        try:
            initialized = binding.initialize(
                str(self.config.mt5_terminal_exe),
                login=self.config.mt5_expected_login,  # type: ignore[arg-type]
                server=self.config.mt5_expected_server,  # type: ignore[arg-type]
                timeout=self.config.mt5_init_timeout_ms,
                portable=self.config.mt5_portable,
            )
            if initialized is not True:
                raise PositionProviderUnavailable("MT5 terminal initialization failed")
            self._connected = True
            self._verify_identity(self._read_identity())
        except PositionProviderUnavailable:
            self.disconnect()
            raise
        except Exception as error:
            self.disconnect()
            raise PositionProviderUnavailable("MT5 account identity could not be established") from error

    def disconnect(self) -> None:
        if self._binding is not None:
            try:
                self._binding.shutdown()
            except Exception:
                # Cleanup failure must not expose any cached position snapshot.
                pass
            finally:
                self._connected = False

    def read_positions(self, symbol: str) -> Sequence[PositionSnapshot]:
        """Return a fresh exact-symbol position snapshot, or unavailable on any uncertainty."""

        if symbol != self.config.symbol:
            raise PositionProviderUnavailable("Requested symbol does not match configured symbol")
        try:
            if not self._connected:
                self.connect()
            before = self._read_identity()
            self._verify_identity(before)

            symbol_info = self._binding.symbol_info(symbol)  # type: ignore[union-attr]
            if symbol_info is None or getattr(symbol_info, "name", None) != symbol:
                raise PositionProviderUnavailable("Configured MT5 symbol is unavailable")

            raw_positions = self._binding.positions_get(symbol=symbol)  # type: ignore[union-attr]
            if raw_positions is None:
                raise PositionProviderUnavailable("MT5 position read failed")

            positions = tuple(
                self._map_position(position)
                for position in raw_positions
                if getattr(position, "symbol", None) == symbol
            )
            after = self._read_identity()
            self._verify_identity(after)
            if before != after:
                raise PositionProviderUnavailable("MT5 terminal or account changed during position read")
            return positions
        except PositionProviderUnavailable:
            self.disconnect()
            raise
        except Exception as error:
            self.disconnect()
            raise PositionProviderUnavailable("MT5 STATUS read is unavailable") from error

    def _get_binding(self) -> MT5ReadBinding:
        if self._binding is None:
            if os.name != "nt":
                raise PositionProviderUnavailable("MT5 provider requires Windows")
            try:
                import MetaTrader5 as mt5  # type: ignore[import-not-found]
            except ImportError as error:
                raise PositionProviderUnavailable("MetaTrader5 package is not installed") from error
            self._binding = mt5  # type: ignore[assignment]
        if self._binding.__version__ != self.config.mt5_expected_package_version:
            raise PositionProviderUnavailable("MetaTrader5 package version mismatch")
        return self._binding

    def _read_identity(self) -> _BindingIdentity:
        binding = self._get_binding()
        terminal = binding.terminal_info()
        account = binding.account_info()
        version = binding.version()
        if terminal is None or account is None or version is None:
            raise PositionProviderUnavailable("MT5 terminal/account identity is unavailable")
        if getattr(terminal, "connected", None) is not True:
            raise PositionProviderUnavailable("MT5 terminal is disconnected")
        terminal_path = getattr(terminal, "path", None)
        data_path = getattr(terminal, "data_path", None)
        if not terminal_path or not data_path:
            raise PositionProviderUnavailable("MT5 terminal paths are unavailable")
        try:
            terminal_build = _strict_int(version[1])
            login = _strict_int(account.login)
            trade_mode = _strict_int(account.trade_mode)
            margin_mode = _strict_int(account.margin_mode)
            server = str(account.server)
        except (AttributeError, IndexError, TypeError, ValueError) as error:
            raise PositionProviderUnavailable("MT5 terminal/account identity is incomplete") from error
        return _BindingIdentity(
            terminal_path=_normalized_path(str(terminal_path)),
            data_path=_normalized_path(str(data_path)),
            login=login,
            server=server,
            trade_mode=trade_mode,
            margin_mode=margin_mode,
            terminal_build=terminal_build,
        )

    def _verify_identity(self, identity: _BindingIdentity) -> None:
        binding = self._get_binding()
        expected_terminal_dir = str(Path(self.config.mt5_terminal_exe).resolve().parent)
        if identity.terminal_path != _normalized_path(expected_terminal_dir):
            raise PositionProviderUnavailable("MT5 terminal executable identity mismatch")
        if identity.data_path != _normalized_path(str(self.config.mt5_expected_data_path)):
            raise PositionProviderUnavailable("MT5 terminal data path mismatch")
        if identity.login != self.config.mt5_expected_login:
            raise PositionProviderUnavailable("MT5 account login mismatch")
        if identity.server != self.config.mt5_expected_server:
            raise PositionProviderUnavailable("MT5 account server mismatch")
        expected_trade_mode = (
            binding.ACCOUNT_TRADE_MODE_DEMO
            if self.config.environment == "uat"
            else binding.ACCOUNT_TRADE_MODE_REAL
        )
        if identity.trade_mode != expected_trade_mode:
            expected_label = "demo" if self.config.environment == "uat" else "live"
            raise PositionProviderUnavailable(f"MT5 account is not the required {expected_label} account")
        mode_constant = {
            "retail_hedging": "ACCOUNT_MARGIN_MODE_RETAIL_HEDGING",
            "retail_netting": "ACCOUNT_MARGIN_MODE_RETAIL_NETTING",
            "exchange": "ACCOUNT_MARGIN_MODE_EXCHANGE",
        }[self.config.mt5_expected_account_mode]  # type: ignore[index]
        if identity.margin_mode != getattr(binding, mode_constant):
            raise PositionProviderUnavailable("MT5 account mode mismatch")
        if identity.terminal_build != self.config.mt5_expected_terminal_build:
            raise PositionProviderUnavailable("MT5 terminal build mismatch")

    def _map_position(self, raw: Any) -> PositionSnapshot:
        binding = self._get_binding()
        try:
            ticket = _strict_int(raw.ticket)
            symbol = str(raw.symbol)
            position_type = _strict_int(raw.type)
            volume = _decimal(raw.volume)
            entry = _decimal(raw.price_open)
            current = _decimal(raw.price_current)
        except (AttributeError, TypeError, ValueError, InvalidOperation) as error:
            raise PositionProviderUnavailable("MT5 returned an invalid position record") from error
        if ticket <= 0 or volume <= 0 or symbol != self.config.symbol:
            raise PositionProviderUnavailable("MT5 returned a position outside the configured identity")
        if position_type == binding.POSITION_TYPE_BUY:
            direction = "BUY"
        elif position_type == binding.POSITION_TYPE_SELL:
            direction = "SELL"
        else:
            raise PositionProviderUnavailable("MT5 returned an unknown position direction")

        return PositionSnapshot(
            ticket=ticket,
            symbol=symbol,
            direction=direction,
            volume=volume,
            entry_price=entry,
            current_price=current,
            stop_loss=_optional_price(getattr(raw, "sl", None)),
            take_profit=_optional_price(getattr(raw, "tp", None)),
            floating_pl=_optional_decimal(getattr(raw, "profit", None)),
            commission=None,
            swap=_optional_decimal(getattr(raw, "swap", None)),
            position_id=_optional_positive_int(getattr(raw, "identifier", None)),
            origin=_position_origin(raw, binding),
        )


def _normalized_path(value: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(value))).rstrip("\\/")


def _decimal(value: object) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise InvalidOperation("non-finite number")
    return result


def _strict_int(value: object) -> int:
    if isinstance(value, bool):
        raise ValueError("boolean is not an integer identity")
    result = int(value)
    if result != value:
        raise ValueError("fractional value is not an integer identity")
    return result


def _optional_decimal(value: object | None) -> Decimal | None:
    if value is None:
        return None
    return _decimal(value)


def _optional_price(value: object | None) -> Decimal | None:
    result = _optional_decimal(value)
    return None if result == Decimal("0") else result


def _optional_positive_int(value: object | None) -> int | None:
    if value is None:
        return None
    try:
        result = _strict_int(value)
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def _position_origin(raw: Any, binding: MT5ReadBinding) -> str:
    """Map MT5's position reason to a verified manual/EA origin when available."""

    reason = getattr(raw, "reason", None)
    manual_reasons = {
        value for name in (
            "POSITION_REASON_CLIENT", "POSITION_REASON_MOBILE", "POSITION_REASON_WEB",
        ) if (value := getattr(binding, name, None)) is not None
    }
    expert_reason = getattr(binding, "POSITION_REASON_EXPERT", None)
    if reason in manual_reasons:
        return "manual"
    if expert_reason is not None and reason == expert_reason:
        return "ea"
    return "ambiguous"
