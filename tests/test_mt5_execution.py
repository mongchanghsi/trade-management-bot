from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from trade_manager.close_preview import TicketPlan
from trade_manager.config import AppConfig
from trade_manager.close_recovery import CloseRecoveryJournal
from trade_manager.models import PositionProviderUnavailable
from trade_manager.mt5_execution import MT5TradeExecutor
from trade_manager.mt5_provider import WindowsMT5PositionProvider


class FakeWriteBinding:
    __version__ = "5.0.6231"
    ACCOUNT_TRADE_MODE_DEMO, ACCOUNT_TRADE_MODE_REAL = 0, 2
    ACCOUNT_MARGIN_MODE_RETAIL_NETTING, ACCOUNT_MARGIN_MODE_EXCHANGE = 0, 1
    ACCOUNT_MARGIN_MODE_RETAIL_HEDGING = 2
    POSITION_TYPE_BUY, POSITION_TYPE_SELL = 0, 1
    POSITION_REASON_CLIENT, POSITION_REASON_EXPERT = 0, 3
    ORDER_TYPE_BUY, ORDER_TYPE_SELL = 0, 1
    DEAL_TYPE_BUY, DEAL_TYPE_SELL = 0, 1
    TRADE_ACTION_DEAL, TRADE_ACTION_SLTP = 1, 6
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    ORDER_TIME_GTC = 0
    TRADE_RETCODE_DONE, TRADE_RETCODE_DONE_PARTIAL = 10009, 10010
    DEAL_ENTRY_OUT = 1
    SYMBOL_TRADE_EXECUTION_MARKET = 2
    SYMBOL_FILLING_FOK, SYMBOL_FILLING_IOC = 1, 2

    def __init__(self, terminal: Path, data: Path) -> None:
        self.terminal, self.data = terminal, data
        self.login, self.server = 123456, "Fictional-Demo"
        self.trade_mode, self.margin_mode = self.ACCOUNT_TRADE_MODE_DEMO, self.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING
        self.connected = True
        self.position = SimpleNamespace(
            ticket=98765, identifier=45678, symbol="XAUUSD.demo", type=self.POSITION_TYPE_BUY,
            volume=1.0, price_open=2310.0, price_current=2312.5, sl=2300.0, tp=2320.0,
            profit=2.5, swap=0.0,
            reason=self.POSITION_REASON_CLIENT,
        )
        self.extra_positions: list[Any] = []
        self.sent: list[dict[str, Any]] = []
        self.deals: tuple[Any, ...] | None = ()
        self.check_result = SimpleNamespace(retcode=0)
        self.during_check = None
        self.send_result = SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=222, deal=333)
        self.changed_during_read = False
        self.history_unavailable = False
        self.change_login_on_send = False

    def initialize(self, *_args: Any, **_kwargs: Any) -> bool: return True
    def shutdown(self) -> None: pass
    def terminal_info(self) -> Any: return SimpleNamespace(connected=self.connected, path=str(self.terminal), data_path=str(self.data))
    def account_info(self) -> Any: return SimpleNamespace(login=self.login, server=self.server, trade_mode=self.trade_mode, margin_mode=self.margin_mode)
    def version(self) -> tuple[int, int, str]: return (500, 5000, "fixture")
    def symbol_info(self, symbol: str) -> Any:
        return SimpleNamespace(name=symbol, volume_min=0.01, volume_max=100.0, volume_step=0.01,
                               trade_tick_size=0.01, point=0.01, trade_stops_level=10,
                               trade_freeze_level=0, filling_mode=self.SYMBOL_FILLING_FOK,
                               trade_exemode=self.SYMBOL_TRADE_EXECUTION_MARKET)
    def symbol_info_tick(self, _symbol: str) -> Any: return SimpleNamespace(bid=2312.5, ask=2312.6, time=1000)
    def positions_get(self, *, symbol: str) -> tuple[Any, ...]:
        values = ([self.position] if self.position is not None else []) + self.extra_positions
        return tuple(position for position in values if position.symbol == symbol)
    def order_check(self, _request: dict[str, Any]) -> Any:
        if self.during_check is not None:
            self.during_check(self)
        return self.check_result
    def order_send(self, request: dict[str, Any]) -> Any:
        self.sent.append(dict(request))
        if self.send_result.retcode not in {self.TRADE_RETCODE_DONE, self.TRADE_RETCODE_DONE_PARTIAL}:
            return self.send_result
        active = next(
            item for item in ([self.position] if self.position is not None else []) + self.extra_positions
            if item.ticket == request["position"]
        )
        if request["action"] == self.TRADE_ACTION_DEAL:
            active.volume -= request["volume"]
            if active.volume == 0:
                if active is self.position:
                    self.position = None
                else:
                    self.extra_positions.remove(active)
            self.deals = (SimpleNamespace(order=222, symbol="XAUUSD.demo", position_id=active.identifier,
                                          entry=self.DEAL_ENTRY_OUT, type=self.DEAL_TYPE_SELL,
                                          volume=request["volume"]),)
        else:
            active.sl = request["sl"]
            active.tp = request["tp"]
        if self.change_login_on_send:
            self.login += 1
        return self.send_result
    def history_deals_get(self, *, ticket: int) -> Any:
        assert ticket == 222
        return None if self.history_unavailable else self.deals


def _setup(tmp_path: Path, **overrides: Any) -> tuple[AppConfig, WindowsMT5PositionProvider, FakeWriteBinding, MT5TradeExecutor, CloseRecoveryJournal]:
    terminal, data = tmp_path / "terminal", tmp_path / "data"
    values = dict(
        bot_token="unused", allowed_user_ids=frozenset({1}), symbol="XAUUSD.demo", environment="uat",
        update_cursor_path=tmp_path / "cursor", log_path=tmp_path / "log", provider_mode="mt5-demo",
        mt5_terminal_exe=terminal / "terminal64.exe", mt5_expected_data_path=data,
        mt5_expected_login=123456, mt5_expected_server="Fictional-Demo",
        mt5_expected_account_mode="retail_hedging", mt5_expected_terminal_build=5000,
        mt5_expected_package_version="5.0.6231",
    )
    values.update(overrides)
    config = AppConfig(**values)
    binding = FakeWriteBinding(terminal, data)
    provider = WindowsMT5PositionProvider(config, binding)
    journal = CloseRecoveryJournal(tmp_path / "journal.json")
    executor = MT5TradeExecutor(config, provider, binding, recovery_journal=journal, clock=lambda: 1000)
    return config, provider, binding, executor, journal


def _prepare_close(journal: CloseRecoveryJournal, plan: TicketPlan, action_id: str = "a" * 64) -> str:
    journal.prepare(action_id=action_id, confirmation_digest=action_id, user_id=1, chat_id=1,
                    environment="uat", action="close_half", symbol=plan.symbol, tickets=(plan,))
    return action_id


def _prepare_stop(journal: CloseRecoveryJournal, position: Any, action: str = "set_sl") -> str:
    action_id = "b" * 64
    plan = TicketPlan(position.ticket, position.position_id, position.symbol, position.direction,
                      position.volume, "manual", None, Decimal("100"), None, None,
                      position.volume, None)
    journal.prepare(action_id=action_id, confirmation_digest=action_id, user_id=1, chat_id=1,
                    environment="uat", action=action, symbol=position.symbol, tickets=(plan,))
    return action_id


def test_sl_and_tp_preflight_reject_crossed_market_quote(tmp_path):
    _, _provider, binding, executor, _journal = _setup(tmp_path)
    binding.symbol_info_tick = lambda _symbol: SimpleNamespace(bid=2313.0, ask=2312.9, time=1000)

    with pytest.raises(PositionProviderUnavailable, match="crossed"):
        executor.validate_stop_context("XAUUSD.demo", "BUY", Decimal("2300"))
    with pytest.raises(PositionProviderUnavailable, match="crossed"):
        executor.validate_take_profit_context("XAUUSD.demo", "BUY", Decimal("2320"))
    assert binding.sent == []


def test_ticket_close_is_reduction_only_and_correlated_with_deal_and_fresh_position(tmp_path):
    _, provider, binding, executor, journal = _setup(tmp_path)
    expected = provider.read_positions("XAUUSD.demo")[0]
    plan = TicketPlan(98765, 45678, "XAUUSD.demo", "BUY", Decimal("1"), "manual",
                      Decimal("0.5"), Decimal("50"), Decimal("0.5"), Decimal("50"),
                      Decimal("0.5"), None)
    action_id = _prepare_close(journal, plan)
    receipt = executor.close_position(plan, expected, action_id=action_id)
    assert receipt.kind == "verified"
    assert receipt.closed_volume == Decimal("0.5")
    request = binding.sent[0]
    assert request["action"] == binding.TRADE_ACTION_DEAL
    assert request["position"] == expected.ticket
    assert request["volume"] <= float(expected.volume)
    assert request["type"] == binding.ORDER_TYPE_SELL
    assert "order" not in request and "position_by" not in request
    assert len(provider.read_positions("XAUUSD.demo")) == 1


def test_full_close_targets_the_existing_ticket_volume_only(tmp_path):
    _, provider, binding, executor, journal = _setup(tmp_path)
    expected = provider.read_positions("XAUUSD.demo")[0]
    plan = TicketPlan(98765, 45678, "XAUUSD.demo", "BUY", Decimal("1"), "manual",
                      Decimal("1"), Decimal("100"), Decimal("1"), Decimal("100"),
                      Decimal("0"), None)
    action_id = _prepare_close(journal, plan)
    receipt = executor.close_position(plan, expected, action_id=action_id)
    assert receipt.kind == "verified"
    assert receipt.closed_volume == Decimal("1.0")
    assert binding.position is None
    assert binding.sent[0]["position"] == expected.ticket
    assert binding.sent[0]["volume"] == 1.0


def test_modify_sl_preserves_existing_tp_and_uses_sltp_only(tmp_path):
    _, provider, binding, executor, journal = _setup(tmp_path)
    expected = provider.read_positions("XAUUSD.demo")[0]
    action_id = _prepare_stop(journal, expected)
    receipt = executor.modify_sl(expected, Decimal("2305.00"), action_id=action_id)
    assert receipt.kind == "verified"
    assert binding.sent[0] == {
        "action": binding.TRADE_ACTION_SLTP, "symbol": "XAUUSD.demo", "position": expected.ticket,
        "sl": 2305.0, "tp": 2320.0,
    }


def test_modify_tp_preserves_existing_sl_and_records_tp_specific_recovery(tmp_path):
    _, provider, binding, executor, journal = _setup(tmp_path)
    expected = provider.read_positions("XAUUSD.demo")[0]
    action_id = _prepare_stop(journal, expected, action="set_tp")
    receipt = executor.modify_tp(expected, Decimal("2325.00"), action_id=action_id)
    assert receipt.kind == "verified"
    request = binding.sent[0]
    assert request["action"] == binding.TRADE_ACTION_SLTP
    assert request["sl"] == 2300.0
    assert request["tp"] == 2325.0
    record = journal.command_record(action_id)["tickets"]["98765"]
    assert record["planned_protection_kind"] == "TP"
    assert record["planned_protection_value"] == "2325.00"
    assert record["verified_protection_value"] == "2325.0"


def test_missing_correlated_deal_history_is_uncertain_not_retried(tmp_path):
    _, provider, binding, executor, journal = _setup(tmp_path)
    expected = provider.read_positions("XAUUSD.demo")[0]
    plan = TicketPlan(98765, 45678, "XAUUSD.demo", "BUY", Decimal("1"), "manual",
                      Decimal("0.5"), Decimal("50"), Decimal("0.5"), Decimal("50"),
                      Decimal("0.5"), None)
    binding.history_unavailable = True
    action_id = _prepare_close(journal, plan)
    receipt = executor.close_position(plan, expected, action_id=action_id)
    assert receipt.kind == "uncertain"
    assert len(binding.sent) == 1


def test_preflight_rejection_prevents_dispatch(tmp_path):
    _, provider, binding, executor, journal = _setup(tmp_path)
    expected = provider.read_positions("XAUUSD.demo")[0]
    binding.check_result = SimpleNamespace(retcode=10016)
    plan = TicketPlan(98765, 45678, "XAUUSD.demo", "BUY", Decimal("1"), "manual",
                      Decimal("0.5"), Decimal("50"), Decimal("0.5"), Decimal("50"),
                      Decimal("0.5"), None)
    action_id = _prepare_close(journal, plan)
    assert executor.close_position(plan, expected, action_id=action_id).kind == "rejected"
    assert binding.sent == []


def test_server_rejection_is_verified_against_unchanged_position(tmp_path):
    _, provider, binding, executor, journal = _setup(tmp_path)
    expected = provider.read_positions("XAUUSD.demo")[0]
    plan = TicketPlan(98765, 45678, "XAUUSD.demo", "BUY", Decimal("1"), "manual",
                      Decimal("0.5"), Decimal("50"), Decimal("0.5"), Decimal("50"),
                      Decimal("0.5"), None)
    action_id = _prepare_close(journal, plan)
    binding.send_result = SimpleNamespace(retcode=10016, order=0, deal=0)
    receipt = executor.close_position(plan, expected, action_id=action_id)
    assert receipt.kind == "rejected"
    record = journal.command_record(action_id)["tickets"]["98765"]
    assert record["state"] == "REJECTED"
    assert "fresh state unchanged" in record["evidence"]


def test_nonterminal_placed_result_is_unresolved_even_if_state_looks_unchanged(tmp_path):
    _, provider, binding, executor, journal = _setup(tmp_path)
    expected = provider.read_positions("XAUUSD.demo")[0]
    plan = TicketPlan(98765, 45678, "XAUUSD.demo", "BUY", Decimal("1"), "manual",
                      Decimal("0.5"), Decimal("50"), Decimal("0.5"), Decimal("50"),
                      Decimal("0.5"), None)
    action_id = _prepare_close(journal, plan)
    binding.send_result = SimpleNamespace(retcode=10008, order=222, deal=0)
    receipt = executor.close_position(plan, expected, action_id=action_id)
    assert receipt.kind == "uncertain"
    assert journal.command_record(action_id)["tickets"]["98765"]["state"] == "UNRESOLVED"
    assert len(binding.sent) == 1


def test_account_change_after_dispatch_is_uncertain_and_journaled(tmp_path):
    _, provider, binding, executor, journal = _setup(tmp_path)
    expected = provider.read_positions("XAUUSD.demo")[0]
    plan = TicketPlan(98765, 45678, "XAUUSD.demo", "BUY", Decimal("1"), "manual",
                      Decimal("0.5"), Decimal("50"), Decimal("0.5"), Decimal("50"),
                      Decimal("0.5"), None)
    action_id = _prepare_close(journal, plan)
    binding.change_login_on_send = True
    receipt = executor.close_position(plan, expected, action_id=action_id)
    assert receipt.kind == "uncertain"
    assert journal.command_record(action_id)["tickets"]["98765"]["state"] == "UNRESOLVED"
    assert len(binding.sent) == 1


def test_real_writes_reject_unsupported_account_mode_and_prod_default(tmp_path):
    with pytest.raises(ValueError, match="retail_hedging"):
        _setup(tmp_path, mt5_expected_account_mode="retail_netting")
    prod_dir = tmp_path / "prod"
    prod_dir.mkdir()
    with pytest.raises(ValueError, match="production writes are disabled"):
        _setup(prod_dir, environment="prod", prod_writes_enabled=False)


def test_close_rejects_a_stale_ticket_before_any_dispatch(tmp_path):
    _, provider, binding, executor, journal = _setup(tmp_path)
    expected = provider.read_positions("XAUUSD.demo")[0]
    plan = TicketPlan(98765, 45678, "XAUUSD.demo", "BUY", Decimal("1"), "manual",
                      Decimal("0.5"), Decimal("50"), Decimal("0.5"), Decimal("50"),
                      Decimal("0.5"), None)
    action_id = _prepare_close(journal, plan)
    binding.position.sl = 2299.0
    receipt = executor.close_position(plan, expected, action_id=action_id)
    assert receipt.kind == "rejected"
    assert binding.sent == []


def test_ticket_change_during_order_check_is_caught_before_dispatch(tmp_path):
    _, provider, binding, executor, journal = _setup(tmp_path)
    expected = provider.read_positions("XAUUSD.demo")[0]
    plan = TicketPlan(98765, 45678, "XAUUSD.demo", "BUY", Decimal("1"), "manual",
                      Decimal("0.5"), Decimal("50"), Decimal("0.5"), Decimal("50"),
                      Decimal("0.5"), None)
    action_id = _prepare_close(journal, plan)
    binding.during_check = lambda active: setattr(active.position, "volume", 0.75)
    receipt = executor.close_position(plan, expected, action_id=action_id)
    assert receipt.kind == "rejected"
    assert binding.sent == []


def test_account_change_during_order_check_prevents_dispatch(tmp_path):
    _, provider, binding, executor, journal = _setup(tmp_path)
    expected = provider.read_positions("XAUUSD.demo")[0]
    plan = TicketPlan(98765, 45678, "XAUUSD.demo", "BUY", Decimal("1"), "manual",
                      Decimal("0.5"), Decimal("50"), Decimal("0.5"), Decimal("50"),
                      Decimal("0.5"), None)
    action_id = _prepare_close(journal, plan)
    binding.during_check = lambda active: setattr(active, "login", 654321)
    with pytest.raises(PositionProviderUnavailable):
        executor.close_position(plan, expected, action_id=action_id)
    assert binding.sent == []


def test_invalid_nonfinite_protection_price_is_rejected_without_send(tmp_path):
    _, provider, binding, executor, journal = _setup(tmp_path)
    expected = provider.read_positions("XAUUSD.demo")[0]
    action_id = _prepare_stop(journal, expected)
    receipt = executor.modify_sl(expected, Decimal("NaN"), action_id=action_id)
    assert receipt.kind == "rejected"
    assert binding.sent == []
    assert executor.validate_take_profit_context("XAUUSD.demo", "BUY", Decimal("Infinity"))
