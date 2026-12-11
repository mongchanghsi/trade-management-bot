from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from trade_manager.config import AppConfig
from trade_manager.main import create_position_provider
from trade_manager.models import PositionProviderUnavailable
from trade_manager.mt5_provider import WindowsMT5PositionProvider


class FakeMT5Binding:
    __version__ = "5.0.6231"
    ACCOUNT_TRADE_MODE_DEMO = 0
    ACCOUNT_TRADE_MODE_REAL = 2
    ACCOUNT_MARGIN_MODE_RETAIL_NETTING = 0
    ACCOUNT_MARGIN_MODE_EXCHANGE = 1
    ACCOUNT_MARGIN_MODE_RETAIL_HEDGING = 2
    POSITION_TYPE_BUY = 0
    POSITION_TYPE_SELL = 1
    POSITION_REASON_CLIENT = 0
    POSITION_REASON_MOBILE = 1
    POSITION_REASON_WEB = 2
    POSITION_REASON_EXPERT = 3

    def __init__(self, terminal_dir: Path, data_dir: Path) -> None:
        self.terminal_dir = terminal_dir
        self.data_dir = data_dir
        self.login = 123456
        self.server = "Fictional-Demo"
        self.trade_mode = self.ACCOUNT_TRADE_MODE_DEMO
        self.margin_mode = self.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING
        self.terminal_build = 5000
        self.connected = True
        self.initialize_result = True
        self.symbol_result: Any = SimpleNamespace(name="XAUUSD.demo")
        self.positions_result: Any = ()
        self.during_positions_read = None
        self.calls: list[str] = []
        self.init_kwargs: dict[str, Any] | None = None

    def initialize(self, path: str, **kwargs: Any) -> bool:
        self.calls.append("initialize")
        self.init_kwargs = {"path": path, **kwargs}
        return self.initialize_result

    def shutdown(self) -> None:
        self.calls.append("shutdown")

    def terminal_info(self) -> Any:
        self.calls.append("terminal_info")
        return SimpleNamespace(
            connected=self.connected,
            path=str(self.terminal_dir),
            data_path=str(self.data_dir),
        )

    def account_info(self) -> Any:
        self.calls.append("account_info")
        return SimpleNamespace(
            login=self.login,
            server=self.server,
            trade_mode=self.trade_mode,
            margin_mode=self.margin_mode,
        )

    def version(self) -> tuple[int, int, str]:
        self.calls.append("version")
        return (500, self.terminal_build, "test-build")

    def symbol_info(self, symbol: str) -> Any:
        self.calls.append("symbol_info")
        return self.symbol_result

    def positions_get(self, *, symbol: str) -> Any:
        self.calls.append("positions_get")
        assert symbol == "XAUUSD.demo"
        if self.during_positions_read is not None:
            self.during_positions_read(self)
        return self.positions_result


def make_config(tmp_path: Path, **overrides: Any) -> AppConfig:
    terminal_exe = tmp_path / "uat-terminal" / "terminal64.exe"
    defaults = {
        "bot_token": "not-used-in-provider-tests",
        "allowed_user_ids": frozenset({111}),
        "symbol": "XAUUSD.demo",
        "environment": "uat",
        "update_cursor_path": tmp_path / "cursor.json",
        "log_path": tmp_path / "uat.log",
        "provider_mode": "mt5-demo",
        "mt5_terminal_exe": terminal_exe,
        "mt5_expected_data_path": tmp_path / "uat-data",
        "mt5_expected_login": 123456,
        "mt5_expected_server": "Fictional-Demo",
        "mt5_expected_account_mode": "retail_hedging",
        "mt5_expected_terminal_build": 5000,
        "mt5_expected_package_version": "5.0.6231",
        "mt5_portable": True,
        "mt5_init_timeout_ms": 60000,
    }
    return AppConfig(**(defaults | overrides))


def make_provider(tmp_path: Path, **config_overrides: Any) -> tuple[WindowsMT5PositionProvider, FakeMT5Binding]:
    config = make_config(tmp_path, **config_overrides)
    binding = FakeMT5Binding(config.mt5_terminal_exe.parent, config.mt5_expected_data_path)
    return WindowsMT5PositionProvider(config, binding), binding


def raw_position(**overrides: Any) -> SimpleNamespace:
    values = {
        "ticket": 98765,
        "symbol": "XAUUSD.demo",
        "type": FakeMT5Binding.POSITION_TYPE_BUY,
        "volume": 0.10,
        "price_open": 2310.25,
        "price_current": 2312.50,
        "sl": 0.0,
        "tp": 2320.0,
        "profit": 0.0,
        "swap": 0.0,
        # A synthetic commission attribute is deliberately ignored.
        "commission": -0.25,
    }
    return SimpleNamespace(**(values | overrides))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("login", 654321),
        ("server", "Unexpected-Demo"),
        ("trade_mode", FakeMT5Binding.ACCOUNT_TRADE_MODE_REAL),
        ("margin_mode", FakeMT5Binding.ACCOUNT_MARGIN_MODE_RETAIL_NETTING),
        ("data_dir", Path("/different/terminal/data")),
        ("terminal_dir", Path("/different/terminal")),
        ("terminal_build", 6000),
    ],
)
def test_identity_mismatch_prevents_position_read(tmp_path, field, value):
    provider, binding = make_provider(tmp_path)
    if field == "data_dir":
        binding.data_dir = value
    elif field == "terminal_dir":
        binding.terminal_dir = value
    else:
        setattr(binding, field, value)

    with pytest.raises(PositionProviderUnavailable):
        provider.read_positions("XAUUSD.demo")

    assert "positions_get" not in binding.calls


def test_initialization_failure_is_unavailable_without_reads(tmp_path):
    provider, binding = make_provider(tmp_path)
    binding.initialize_result = False

    with pytest.raises(PositionProviderUnavailable):
        provider.read_positions("XAUUSD.demo")

    assert "positions_get" not in binding.calls


def test_package_version_mismatch_is_unavailable_without_reads(tmp_path):
    provider, binding = make_provider(tmp_path)
    binding.__version__ = "5.0.9999"

    with pytest.raises(PositionProviderUnavailable):
        provider.read_positions("XAUUSD.demo")

    assert "positions_get" not in binding.calls


def test_disconnected_terminal_prevents_position_read(tmp_path):
    provider, binding = make_provider(tmp_path)
    binding.connected = False

    with pytest.raises(PositionProviderUnavailable):
        provider.read_positions("XAUUSD.demo")

    assert "positions_get" not in binding.calls


def test_changed_account_binding_during_read_discards_positions(tmp_path):
    provider, binding = make_provider(tmp_path)
    binding.positions_result = (raw_position(),)
    binding.during_positions_read = lambda active: setattr(active, "login", 654321)

    with pytest.raises(PositionProviderUnavailable):
        provider.read_positions("XAUUSD.demo")

    assert binding.calls.count("positions_get") == 1


def test_positions_none_is_failure_but_empty_tuple_is_verified_empty(tmp_path):
    provider, binding = make_provider(tmp_path)
    binding.positions_result = None
    with pytest.raises(PositionProviderUnavailable):
        provider.read_positions("XAUUSD.demo")

    binding.login = 123456
    binding.positions_result = ()
    assert provider.read_positions("XAUUSD.demo") == ()


def test_exact_symbol_filter_and_status_field_mapping(tmp_path):
    provider, binding = make_provider(tmp_path)
    binding.positions_result = (
        raw_position(),
        raw_position(ticket=98766, symbol="XAUUSD.demo.pro"),
    )

    positions = provider.read_positions("XAUUSD.demo")

    assert len(positions) == 1
    position = positions[0]
    assert position.ticket == 98765
    assert position.symbol == "XAUUSD.demo"
    assert position.direction == "BUY"
    assert position.volume == Decimal("0.1")
    assert position.entry_price == Decimal("2310.25")
    assert position.current_price == Decimal("2312.5")
    assert position.stop_loss is None
    assert position.take_profit == Decimal("2320.0")
    assert position.floating_pl == Decimal("0.0")
    assert position.swap == Decimal("0.0")
    assert position.commission is None
    assert provider.is_simulated is False


@pytest.mark.parametrize(
    ("reason", "expected"),
    [(0, "manual"), (1, "manual"), (2, "manual"), (3, "ea"), (99, "ambiguous"), (None, "ambiguous")],
)
def test_position_origin_is_mapped_from_mt5_reason_or_remains_ambiguous(tmp_path, reason, expected):
    provider, binding = make_provider(tmp_path)
    binding.positions_result = (raw_position(reason=reason),)

    position = provider.read_positions("XAUUSD.demo")[0]

    assert position.origin == expected


def test_unavailable_symbol_does_not_become_empty_positions(tmp_path):
    provider, binding = make_provider(tmp_path)
    binding.symbol_result = None

    with pytest.raises(PositionProviderUnavailable):
        provider.read_positions("XAUUSD.demo")

    assert "positions_get" not in binding.calls


def test_nonmatching_symbol_info_prevents_position_read(tmp_path):
    provider, binding = make_provider(tmp_path)
    binding.symbol_result = SimpleNamespace(name="XAUUSD.other")

    with pytest.raises(PositionProviderUnavailable):
        provider.read_positions("XAUUSD.demo")

    assert "positions_get" not in binding.calls


def test_fractional_ticket_is_rejected_instead_of_truncated(tmp_path):
    provider, binding = make_provider(tmp_path)
    binding.positions_result = (raw_position(ticket=98765.5),)

    with pytest.raises(PositionProviderUnavailable):
        provider.read_positions("XAUUSD.demo")


def test_mt5_provider_requires_uat_or_prod_and_non_fixture_symbol(tmp_path):
    binding = FakeMT5Binding(tmp_path / "uat-terminal", tmp_path / "uat-data")
    with pytest.raises(ValueError, match="requires UAT/prod"):
        WindowsMT5PositionProvider(make_config(tmp_path, environment="local"), binding)
    with pytest.raises(ValueError, match="requires UAT/prod"):
        WindowsMT5PositionProvider(make_config(tmp_path, symbol="MOCK_GOLD"), binding)
    with pytest.raises(ValueError, match="requires UAT/prod"):
        WindowsMT5PositionProvider(make_config(tmp_path, symbol="MOCK_GOLD.SIM"), binding)


def test_prod_provider_accepts_only_expected_live_account(tmp_path):
    provider, binding = make_provider(tmp_path, environment="prod")
    binding.trade_mode = binding.ACCOUNT_TRADE_MODE_REAL
    binding.positions_result = (raw_position(),)
    result = provider.read_positions("XAUUSD.demo")
    assert len(result) == 1
    assert result[0].ticket == 98765
    assert binding.calls.count("positions_get") == 1

    wrong_account_provider, wrong_binding = make_provider(tmp_path / "wrong", environment="prod")
    wrong_binding.trade_mode = wrong_binding.ACCOUNT_TRADE_MODE_REAL
    wrong_binding.login = 999999
    with pytest.raises(PositionProviderUnavailable, match="login mismatch"):
        wrong_account_provider.read_positions("XAUUSD.demo")
    assert "positions_get" not in wrong_binding.calls


def test_prod_provider_rejects_demo_account_without_position_read(tmp_path):
    provider, binding = make_provider(tmp_path, environment="prod")
    # Fake binding defaults to demo, which must never satisfy production identity.
    with pytest.raises(PositionProviderUnavailable, match="required live account"):
        provider.read_positions("XAUUSD.demo")
    assert "positions_get" not in binding.calls


def test_mock_provider_selection_does_not_import_or_initialize_mt5(tmp_path):
    config = make_config(tmp_path, provider_mode="mock")
    provider = create_position_provider(config)
    assert provider.is_simulated is True
