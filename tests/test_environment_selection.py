from __future__ import annotations

import sys

import pytest

from trade_manager.config import AppConfig
from trade_manager.main import create_position_provider
from trade_manager.mt5_provider import WindowsMT5PositionProvider


def _base_environment(monkeypatch, environment: str | None) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN_NOT_REAL")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "111")
    if environment is None:
        monkeypatch.delenv("TRADE_MANAGER_ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("TRADE_MANAGER_ENVIRONMENT", environment)
    monkeypatch.delenv("TRADE_MANAGER_PROVIDER", raising=False)
    monkeypatch.delenv("TRADE_MANAGER_MOCK_SCENARIO", raising=False)
    for name in (
        "MT5_TERMINAL_EXE", "MT5_EXPECTED_DATA_PATH", "MT5_EXPECTED_LOGIN",
        "MT5_EXPECTED_SERVER", "MT5_EXPECTED_ACCOUNT_MODE",
        "MT5_EXPECTED_TERMINAL_BUILD", "MT5_EXPECTED_PACKAGE_VERSION",
        "MT5_UAT_TICK_TIMESTAMP_OFFSET_MINUTES",
        "MT5_UAT_TICK_TIMESTAMP_OFFSET_SERVER",
    ):
        monkeypatch.delenv(name, raising=False)


def _configure_mt5_identity(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("TRADE_MANAGER_SYMBOL", "XAUUSD.demo")
    monkeypatch.setenv("MT5_TERMINAL_EXE", r"C:\UAT\terminal64.exe")
    monkeypatch.setenv("MT5_EXPECTED_DATA_PATH", r"C:\UAT\data")
    monkeypatch.setenv("MT5_EXPECTED_LOGIN", "12345")
    monkeypatch.setenv("MT5_EXPECTED_SERVER", "Fictional-Server")
    monkeypatch.setenv("MT5_EXPECTED_ACCOUNT_MODE", "retail_hedging")
    monkeypatch.setenv("MT5_EXPECTED_TERMINAL_BUILD", "5000")
    monkeypatch.setenv("MT5_EXPECTED_PACKAGE_VERSION", "5.0.6231")


def test_local_needs_no_mt5_configuration_and_accepts_legacy_alias(monkeypatch):
    _base_environment(monkeypatch, "local-mock")
    config = AppConfig.from_environment()
    assert config.environment == "local"
    assert config.provider_mode == "mock"
    assert config.mt5_terminal_exe is None
    assert config.mock_scenario == "multiple"


@pytest.mark.parametrize(("environment", "provider"), [("local", "mt5-demo"), ("uat", "mock"), ("prod", "mock")])
def test_legacy_provider_conflicts_are_rejected_with_migration_help(
    monkeypatch, environment, provider,
):
    _base_environment(monkeypatch, environment)
    monkeypatch.setenv("TRADE_MANAGER_PROVIDER", provider)
    with pytest.raises(ValueError, match="remove the deprecated TRADE_MANAGER_PROVIDER line"):
        AppConfig.from_environment()


@pytest.mark.parametrize("environment", [None, "", "production", "demo"])
def test_missing_or_unknown_environment_is_rejected(monkeypatch, environment):
    _base_environment(monkeypatch, environment)
    with pytest.raises(ValueError, match="TRADE_MANAGER_ENVIRONMENT"):
        AppConfig.from_environment()


@pytest.mark.parametrize("environment", ["uat", "prod"])
def test_environment_derives_mt5_provider_for_uat_and_prod(monkeypatch, environment):
    _base_environment(monkeypatch, environment)
    _configure_mt5_identity(monkeypatch)
    config = AppConfig.from_environment()
    assert config.environment == environment
    assert config.provider_mode == "mt5-demo"
    assert config.mt5_expected_login == 12345
    assert config.prod_writes_enabled is False
    assert config.mt5_uat_tick_timestamp_offset_minutes == 0


def test_uat_tick_timestamp_offset_is_bound_to_exact_verified_server(monkeypatch):
    _base_environment(monkeypatch, "uat")
    _configure_mt5_identity(monkeypatch)
    monkeypatch.setenv("MT5_UAT_TICK_TIMESTAMP_OFFSET_MINUTES", "120")
    monkeypatch.setenv("MT5_UAT_TICK_TIMESTAMP_OFFSET_SERVER", "Fictional-Server")

    config = AppConfig.from_environment()

    assert config.mt5_uat_tick_timestamp_offset_minutes == 120
    assert config.quote_timestamp_offset_minutes_for_verified_server("Fictional-Server") == 120
    with pytest.raises(ValueError, match="not bound to the verified server"):
        config.quote_timestamp_offset_minutes_for_verified_server("Another-Server")

    monkeypatch.setenv("MT5_UAT_TICK_TIMESTAMP_OFFSET_SERVER", "fictional-server")
    with pytest.raises(ValueError, match="case-sensitive"):
        AppConfig.from_environment()


@pytest.mark.parametrize("environment", ["local", "prod"])
@pytest.mark.parametrize("configured_offset", ["0", "120"])
def test_uat_tick_timestamp_offset_is_rejected_outside_uat(monkeypatch, environment, configured_offset):
    _base_environment(monkeypatch, environment)
    if environment == "prod":
        _configure_mt5_identity(monkeypatch)
    monkeypatch.setenv("MT5_UAT_TICK_TIMESTAMP_OFFSET_MINUTES", configured_offset)
    monkeypatch.setenv("MT5_UAT_TICK_TIMESTAMP_OFFSET_SERVER", "Fictional-Server")

    with pytest.raises(ValueError, match="valid only in UAT"):
        AppConfig.from_environment()


def test_production_write_opt_in_is_false_by_default_and_only_valid_in_prod(monkeypatch):
    _base_environment(monkeypatch, "prod")
    _configure_mt5_identity(monkeypatch)
    assert AppConfig.from_environment().prod_writes_enabled is False
    monkeypatch.setenv("TRADE_MANAGER_PROD_WRITES_ENABLED", "true")
    assert AppConfig.from_environment().prod_writes_enabled is True

    _base_environment(monkeypatch, "uat")
    _configure_mt5_identity(monkeypatch)
    monkeypatch.setenv("TRADE_MANAGER_PROD_WRITES_ENABLED", "true")
    with pytest.raises(ValueError, match="valid only in prod"):
        AppConfig.from_environment()


def test_production_write_opt_in_rejects_unknown_value(monkeypatch):
    _base_environment(monkeypatch, "prod")
    _configure_mt5_identity(monkeypatch)
    monkeypatch.setenv("TRADE_MANAGER_PROD_WRITES_ENABLED", "yes")
    with pytest.raises(ValueError, match="must be 'true' or 'false'"):
        AppConfig.from_environment()


def test_uat_or_prod_selection_never_falls_back_to_mock(monkeypatch):
    _base_environment(monkeypatch, "prod")
    _configure_mt5_identity(monkeypatch)
    config = AppConfig.from_environment()
    monkeypatch.setattr("trade_manager.main.os.name", "nt")
    provider = create_position_provider(config)
    assert isinstance(provider, WindowsMT5PositionProvider)
    assert provider.is_simulated is False
