"""Environment configuration with environment-derived position providers."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ProviderMode = Literal["mock", "mt5-demo"]
MockScenario = Literal["single", "multiple"]
ACCOUNT_MODES = {"retail_hedging", "retail_netting", "exchange"}


@dataclass(frozen=True, slots=True)
class AppConfig:
    bot_token: str
    allowed_user_ids: frozenset[int]
    symbol: str
    environment: str
    update_cursor_path: Path
    log_path: Path
    mock_close_journal_path: Path = Path(".state/mock-close-recovery.json")
    user_settings_path: Path = Path(".state/user-settings.json")
    provider_mode: ProviderMode = "mock"
    mt5_terminal_exe: Path | None = None
    mt5_expected_data_path: Path | None = None
    mt5_expected_login: int | None = None
    mt5_expected_server: str | None = None
    mt5_expected_account_mode: str | None = None
    mt5_expected_terminal_build: int | None = None
    mt5_expected_package_version: str = "5.0.6231"
    mt5_uat_tick_timestamp_offset_minutes: int = 0
    mt5_uat_tick_timestamp_offset_server: str | None = None
    mt5_portable: bool = False
    mt5_init_timeout_ms: int = 60_000
    prod_writes_enabled: bool = False
    confirmation_ttl_seconds: int = 60
    mock_scenario: MockScenario = "multiple"

    def quote_timestamp_offset_minutes_for_verified_server(self, server: str) -> int:
        """Return the explicitly configured UAT-only correction after server binding."""

        offset = self.mt5_uat_tick_timestamp_offset_minutes
        if offset == 0:
            return 0
        if (
            self.environment != "uat"
            or offset != 120
            or not self.mt5_uat_tick_timestamp_offset_server
            or self.mt5_expected_server != self.mt5_uat_tick_timestamp_offset_server
            or server != self.mt5_uat_tick_timestamp_offset_server
        ):
            raise ValueError("UAT tick timestamp correction is not bound to the verified server")
        return offset

    @classmethod
    def from_environment(cls) -> "AppConfig":
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise ValueError("TELEGRAM_BOT_TOKEN is required to run the bot")

        raw_ids = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "")
        try:
            allowed_ids = frozenset(
                int(part.strip())
                for part in raw_ids.split(",")
                if part.strip()
            )
        except ValueError as error:
            raise ValueError("TELEGRAM_ALLOWED_USER_IDS must be comma-separated integers") from error
        if not allowed_ids or any(user_id <= 0 for user_id in allowed_ids):
            raise ValueError("TELEGRAM_ALLOWED_USER_IDS must contain positive numeric IDs")

        symbol = os.environ.get("TRADE_MANAGER_SYMBOL", "MOCK_GOLD").strip()
        raw_environment = os.environ.get("TRADE_MANAGER_ENVIRONMENT", "").strip().lower()
        if not raw_environment:
            raise ValueError(
                "TRADE_MANAGER_ENVIRONMENT is required; choose 'local', 'uat', or 'prod'"
            )
        environment_aliases = {"local-mock": "local"}
        environment = environment_aliases.get(raw_environment, raw_environment)
        if environment not in {"local", "uat", "prod"}:
            raise ValueError(
                "TRADE_MANAGER_ENVIRONMENT must be 'local', 'uat', or 'prod' "
                "('local-mock' is accepted as a legacy alias for 'local')"
            )
        if not symbol:
            raise ValueError("TRADE_MANAGER_SYMBOL cannot be empty")

        cursor_path = Path(
            os.environ.get(
                "TRADE_MANAGER_UPDATE_CURSOR",
                ".state/telegram-update-cursor.json",
            )
        )
        close_journal_path = Path(
            os.environ.get(
                "TRADE_MANAGER_CLOSE_JOURNAL_PATH",
                ".state/mock-close-recovery.json",
            )
        )
        user_settings_path = Path(
            os.environ.get("TRADE_MANAGER_USER_SETTINGS_PATH", ".state/user-settings.json")
        )
        log_path = Path(os.environ.get("TRADE_MANAGER_LOG_PATH", f".logs/{environment}.log"))
        provider_mode: ProviderMode = "mock" if environment == "local" else "mt5-demo"
        raw_prod_writes = os.environ.get("TRADE_MANAGER_PROD_WRITES_ENABLED", "false").strip().lower()
        if raw_prod_writes not in {"true", "false"}:
            raise ValueError("TRADE_MANAGER_PROD_WRITES_ENABLED must be 'true' or 'false'")
        prod_writes_enabled = raw_prod_writes == "true"
        if prod_writes_enabled and environment != "prod":
            raise ValueError("TRADE_MANAGER_PROD_WRITES_ENABLED=true is valid only in prod")
        offset_name = "MT5_UAT_TICK_TIMESTAMP_OFFSET_MINUTES"
        server_name = "MT5_UAT_TICK_TIMESTAMP_OFFSET_SERVER"
        raw_tick_offset = os.environ.get(offset_name, "").strip()
        tick_offset_server = os.environ.get(server_name, "").strip()
        if environment != "uat" and (raw_tick_offset or tick_offset_server):
            raise ValueError(
                "MT5_UAT_TICK_TIMESTAMP_OFFSET_* settings are valid only in UAT; "
                "remove them from local or prod configuration"
            )
        legacy_provider = os.environ.get("TRADE_MANAGER_PROVIDER", "").strip().lower()
        if legacy_provider:
            expected_legacy_provider = provider_mode
            if legacy_provider not in {"mock", "mt5-demo"}:
                raise ValueError(
                    "TRADE_MANAGER_PROVIDER is deprecated; remove it from .env and use "
                    "TRADE_MANAGER_ENVIRONMENT=local, uat, or prod"
                )
            if legacy_provider != expected_legacy_provider:
                raise ValueError(
                    f"TRADE_MANAGER_PROVIDER={legacy_provider} conflicts with "
                    f"TRADE_MANAGER_ENVIRONMENT={environment}; remove the deprecated "
                    "TRADE_MANAGER_PROVIDER line from .env (environment selects the data source)"
                )
        default_scenario = "multiple" if environment == "local" else "single"
        raw_mock_scenario = os.environ.get(
            "TRADE_MANAGER_MOCK_SCENARIO", default_scenario
        ).strip().lower()
        if environment == "local":
            if raw_mock_scenario not in {"single", "multiple"}:
                raise ValueError("TRADE_MANAGER_MOCK_SCENARIO must be 'single' or 'multiple'")
        elif raw_mock_scenario not in {"single", "multiple"}:
            raise ValueError("TRADE_MANAGER_MOCK_SCENARIO must be 'single' or 'multiple'")
        elif raw_mock_scenario == "multiple":
            raise ValueError("TRADE_MANAGER_MOCK_SCENARIO is available only when TRADE_MANAGER_ENVIRONMENT=local")

        mt5_values: dict[str, object] = {}
        if environment in {"uat", "prod"}:
            if sys.platform != "win32":
                raise ValueError("TRADE_MANAGER_ENVIRONMENT=uat or prod requires Windows MT5")
            if not os.environ.get("TRADE_MANAGER_SYMBOL", "").strip() or symbol.startswith("MOCK_"):
                raise ValueError("Set TRADE_MANAGER_SYMBOL to the exact configured broker symbol")
            terminal_exe = os.environ.get("MT5_TERMINAL_EXE", "").strip()
            expected_data_path = os.environ.get("MT5_EXPECTED_DATA_PATH", "").strip()
            raw_login = os.environ.get("MT5_EXPECTED_LOGIN", "").strip()
            expected_server = os.environ.get("MT5_EXPECTED_SERVER", "").strip()
            expected_mode = os.environ.get("MT5_EXPECTED_ACCOUNT_MODE", "").strip().lower()
            raw_build = os.environ.get("MT5_EXPECTED_TERMINAL_BUILD", "").strip()
            package_version = os.environ.get("MT5_EXPECTED_PACKAGE_VERSION", "5.0.6231").strip()
            missing = [
                name for name, value in (
                    ("MT5_TERMINAL_EXE", terminal_exe),
                    ("MT5_EXPECTED_DATA_PATH", expected_data_path),
                ("MT5_EXPECTED_LOGIN", raw_login),
                    ("MT5_EXPECTED_SERVER", expected_server),
                    ("MT5_EXPECTED_ACCOUNT_MODE", expected_mode),
                    ("MT5_EXPECTED_TERMINAL_BUILD", raw_build),
                    ("MT5_EXPECTED_PACKAGE_VERSION", package_version),
                ) if not value
            ]
            if missing:
                raise ValueError("Missing required MT5 identity settings: " + ", ".join(missing))
            try:
                login = int(raw_login)
                terminal_build = int(raw_build)
                timeout_ms = int(os.environ.get("MT5_INIT_TIMEOUT_MS", "60000"))
            except ValueError as error:
                raise ValueError("MT5 login, terminal build and timeout must be integers") from error
            if login <= 0 or terminal_build <= 0 or timeout_ms <= 0:
                raise ValueError("MT5 login, terminal build and timeout must be positive")
            if expected_mode not in ACCOUNT_MODES:
                raise ValueError("MT5_EXPECTED_ACCOUNT_MODE must be retail_hedging, retail_netting, or exchange")
            if raw_tick_offset:
                try:
                    tick_offset_minutes = int(raw_tick_offset)
                except ValueError as error:
                    raise ValueError(f"{offset_name} must be 120 when enabled") from error
                if tick_offset_minutes != 120:
                    raise ValueError(f"{offset_name} accepts only 120 or an omitted UTC default")
                if not tick_offset_server:
                    raise ValueError(f"{server_name} must exactly identify the verified UAT server")
                if tick_offset_server != expected_server:
                    raise ValueError(
                        f"{server_name} must exactly match MT5_EXPECTED_SERVER; "
                        "server matching is case-sensitive"
                    )
            else:
                tick_offset_minutes = 0
                if tick_offset_server:
                    raise ValueError(f"{server_name} requires {offset_name}=120")
            portable_text = os.environ.get("MT5_PORTABLE", "false").strip().lower()
            if portable_text not in {"true", "false"}:
                raise ValueError("MT5_PORTABLE must be 'true' or 'false'")
            mt5_values = {
                "mt5_terminal_exe": Path(terminal_exe),
                "mt5_expected_data_path": Path(expected_data_path),
                "mt5_expected_login": login,
                "mt5_expected_server": expected_server,
                "mt5_expected_account_mode": expected_mode,
                "mt5_expected_terminal_build": terminal_build,
                "mt5_expected_package_version": package_version,
                "mt5_uat_tick_timestamp_offset_minutes": tick_offset_minutes,
                "mt5_uat_tick_timestamp_offset_server": tick_offset_server or None,
                "mt5_portable": portable_text == "true",
                "mt5_init_timeout_ms": timeout_ms,
            }
        return cls(
            bot_token=token,
            allowed_user_ids=allowed_ids,
            symbol=symbol,
            environment=environment,
            update_cursor_path=cursor_path,
            mock_close_journal_path=close_journal_path,
            user_settings_path=user_settings_path,
            log_path=log_path,
            provider_mode=provider_mode,  # type: ignore[arg-type]
            prod_writes_enabled=prod_writes_enabled,
            mock_scenario=raw_mock_scenario,  # type: ignore[arg-type]
            **mt5_values,
        )

