"""Durable command recovery journal for mock close simulations only."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any
from typing import Literal

if TYPE_CHECKING:
    from .close_preview import TicketPlan

JournalAction = Literal[
    "close_third", "close_half", "close_all", "be_now", "basket_be", "set_sl", "close_30_be", "close_half_be",
    "close_third_be", "set_tp",
]

JOURNAL_VERSION = 1
FINAL_TICKET_STATES = {
    "VERIFIED", "PARTIAL", "REJECTED", "SKIPPED", "NOT_PROCESSED", "UNRESOLVED"
}
FINAL_BE_STATES = {"VERIFIED", "REJECTED", "NOT_PROCESSED", "UNRESOLVED", "SKIPPED", "NOT_APPLICABLE"}


class CloseJournalError(RuntimeError):
    """The close recovery journal cannot safely record or read state."""


class CloseCommandReplay(CloseJournalError):
    """An already-recorded confirmation/action ID cannot be dispatched again."""


class CloseRecoveryJournal:
    """Atomic local JSON journal; never stores current position snapshots."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._data: dict[str, Any] = {"version": JOURNAL_VERSION, "commands": {}}
        self._blocked_reason: str | None = None
        self._load()
        if self._blocked_reason is None:
            self._recover_after_restart()

    @property
    def block_message(self) -> str | None:
        if self._blocked_reason is not None:
            return (
                "Trade writes are blocked because the recovery journal is "
                f"{self._blocked_reason}. STATUS remains available. No previous approval will be replayed; "
                "operator reconciliation is required."
            )
        unresolved: list[str] = []
        for action_id, command in self._data["commands"].items():
            # Treat command-level unresolved state as authoritative even if a
            # damaged/older record has no ticket still marked unresolved.
            if command["state"] == "UNRESOLVED":
                unresolved.append(
                    f"{command['action']} command (recovery id {action_id[:12]})"
                )
            for ticket, record in command["tickets"].items():
                if record["state"] in {"DISPATCHING", "UNRESOLVED"}:
                    unresolved.append(
                        f"{command['action']} ticket {ticket} (recovery id {action_id[:12]})"
                    )
                if record.get("be_state") in {"BE_DISPATCHING", "UNRESOLVED"}:
                    unresolved.append(
                        f"{command['action']} BE ticket {ticket} (recovery id {action_id[:12]})"
                    )
        if unresolved:
            return (
                "Trade writes are blocked pending recovery for " + ", ".join(unresolved)
                + ". STATUS remains available. No retry was sent; operator reconciliation is required."
            )
        incomplete = [
            f"{command['action']} (recovery id {action_id[:12]})"
            for action_id, command in self._data["commands"].items()
            if command["state"] in {"PREPARED", "ACTIVE"}
        ]
        if incomplete:
            return (
                "Trade writes are blocked because an earlier command did not reach a durable terminal state: "
                + ", ".join(incomplete)
                + ". STATUS remains available. No previous approval will be replayed; restart/recovery is required."
            )
        return None

    @property
    def blocked(self) -> bool:
        return self.block_message is not None

    def prepare(
        self,
        *,
        action_id: str,
        confirmation_digest: str,
        user_id: int,
        chat_id: int,
        environment: str,
        action: JournalAction,
        symbol: str,
        tickets: tuple[TicketPlan, ...],
        be_targets: dict[int, Decimal | None] | None = None,
    ) -> None:
        """Persist consumed-command identity and the fixed plan before dispatch."""

        self._ensure_writable()
        if action_id in self._data["commands"]:
            raise CloseCommandReplay("This approved close command is already recorded")
        ticket_records: dict[str, dict[str, Any]] = {}
        for plan in tickets:
            ticket_records[str(plan.ticket)] = {
                "position_id": plan.position_id,
                "symbol": plan.symbol,
                "direction": plan.direction,
                "volume": str(plan.volume),
                "origin": plan.origin,
                "stop_loss": _decimal_or_none(plan.stop_loss),
                "take_profit": _decimal_or_none(plan.take_profit),
                "requested_volume": _decimal_or_none(plan.requested_volume),
                "planned_volume": _decimal_or_none(plan.planned_volume),
                "requested_percentage": str(plan.requested_percentage),
                "state": (
                    "SKIPPED" if action in {"be_now", "basket_be", "set_sl", "set_tp"} or plan.skip_reason is not None else "PREPARED"
                ),
                "evidence": "protective-level-only action; no close leg" if action in {"be_now", "basket_be", "set_sl", "set_tp"} else plan.skip_reason,
                "verified_closed_volume": None,
                "be_state": "PREPARED" if action in {"be_now", "basket_be", "set_sl", "set_tp", "close_30_be", "close_half_be", "close_third_be"}
                and plan.skip_reason is None else "NOT_APPLICABLE",
                "planned_stop_loss": _decimal_or_none((be_targets or {}).get(plan.ticket)),
                "verified_stop_loss": None,
                "planned_protection_kind": None,
                "planned_protection_value": None,
                "verified_protection_value": None,
                "be_evidence": None,
            }
        self._data["commands"][action_id] = {
            "confirmation_digest": confirmation_digest,
            "user_id": user_id,
            "chat_id": chat_id,
            "environment": environment,
            "action": action,
            "symbol": symbol,
            "state": "PREPARED",
            "tickets": ticket_records,
        }
        self._persist()

    def begin_dispatch(self, action_id: str, ticket: int) -> None:
        """Durably write DISPATCHING immediately before simulator handoff."""

        self._ensure_writable(current_action_id=action_id)
        command = self._command(action_id)
        record = self._ticket(command, ticket)
        if record["state"] != "PREPARED":
            raise CloseCommandReplay("Ticket is not in a dispatchable prepared state")
        record["state"] = "DISPATCHING"
        record["evidence"] = "dispatch intent durably recorded; outcome not yet recorded"
        command["state"] = "ACTIVE"
        self._persist()

    def record_ticket(
        self,
        action_id: str,
        ticket: int,
        *,
        state: str,
        evidence: str,
        verified_closed_volume: Decimal | None = None,
    ) -> None:
        """Persist verification or uncertainty for one previously dispatched ticket."""

        if state not in FINAL_TICKET_STATES:
            raise ValueError("invalid recovery ticket state")
        command = self._command(action_id)
        record = self._ticket(command, ticket)
        if record["state"] not in {"DISPATCHING", "PREPARED"}:
            raise CloseCommandReplay("Ticket already has a terminal recovery result")
        record["state"] = state
        record["evidence"] = evidence
        record["verified_closed_volume"] = _decimal_or_none(verified_closed_volume)
        self._persist()

    def begin_be_dispatch(self, action_id: str, ticket: int, target: Decimal) -> None:
        """Persist stop intent immediately before the mock SL handoff."""

        self.begin_protection_dispatch(action_id, ticket, kind="SL", target=target)

    def begin_protection_dispatch(
        self, action_id: str, ticket: int, *, kind: str, target: Decimal,
    ) -> None:
        """Persist SL or TP intent immediately before the adapter dispatch."""

        self._ensure_writable(current_action_id=action_id)
        command = self._command(action_id)
        record = self._ticket(command, ticket)
        if kind not in {"SL", "TP"} or record.get("be_state") != "PREPARED" or not target.is_finite() or target <= 0:
            raise CloseCommandReplay("protective-level leg is not in a dispatchable prepared state")
        record["planned_protection_kind"] = kind
        record["planned_protection_value"] = str(target)
        if kind == "SL":
            record["planned_stop_loss"] = str(target)
        record["be_state"] = "BE_DISPATCHING"
        record["be_evidence"] = f"{kind} dispatch intent durably recorded; outcome not yet recorded"
        command["state"] = "ACTIVE"
        self._persist()

    def record_be(
        self,
        action_id: str,
        ticket: int,
        *,
        state: str,
        evidence: str,
        verified_stop_loss: Decimal | None = None,
        verified_take_profit: Decimal | None = None,
    ) -> None:
        if state not in {"VERIFIED", "REJECTED", "NOT_PROCESSED", "UNRESOLVED"}:
            raise ValueError("invalid BE recovery state")
        command = self._command(action_id)
        record = self._ticket(command, ticket)
        if record.get("be_state") not in {"BE_DISPATCHING", "PREPARED"}:
            raise CloseCommandReplay("BE ticket already has a terminal recovery result")
        record["be_state"] = state
        record["be_evidence"] = evidence
        record["verified_stop_loss"] = _decimal_or_none(verified_stop_loss)
        verified_protection = (
            verified_take_profit if record.get("planned_protection_kind") == "TP"
            else verified_stop_loss
        )
        record["verified_protection_value"] = _decimal_or_none(verified_protection)
        self._persist()

    def finish(self, action_id: str, *, state: str = "COMPLETED") -> None:
        if state not in {"COMPLETED", "ABANDONED", "UNRESOLVED"}:
            raise ValueError("invalid recovery command state")
        command = self._command(action_id)
        command["state"] = state
        self._persist()

    def command_record(self, action_id: str) -> dict[str, Any]:
        """Return a defensive copy for recovery reporting and offline tests."""

        return json.loads(json.dumps(self._command(action_id)))

    def _load(self) -> None:
        try:
            with self.path.open("r", encoding="utf-8") as journal_file:
                loaded = json.load(journal_file)
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            self._blocked_reason = "unreadable or corrupt"
            return
        if (
            not isinstance(loaded, dict)
            or type(loaded.get("version")) is not int
            or loaded.get("version") != JOURNAL_VERSION
            or not isinstance(loaded.get("commands"), dict)
        ):
            self._blocked_reason = "corrupt or unsupported"
            return
        try:
            for action_id, command in loaded["commands"].items():
                if not isinstance(action_id, str) or len(action_id) != 64:
                    raise ValueError("invalid action ID")
                if any(character not in "0123456789abcdef" for character in action_id):
                    raise ValueError("invalid action ID")
                if not isinstance(command, dict) or not isinstance(command.get("tickets"), dict):
                    raise ValueError("invalid command record")
                required_command_fields = {
                    "confirmation_digest", "user_id", "chat_id", "environment",
                    "action", "symbol", "state", "tickets",
                }
                if not required_command_fields.issubset(command):
                    raise ValueError("missing command fields")
                if command["action"] not in {
                    "close_third", "close_half", "close_all", "be_now", "basket_be", "set_sl", "close_30_be", "close_half_be",
                    "close_third_be", "set_tp",
                }:
                    raise ValueError("invalid command action")
                if not all(isinstance(command[field], str) and command[field] for field in (
                    "confirmation_digest", "environment", "symbol"
                )):
                    raise ValueError("invalid command identity")
                if len(command["confirmation_digest"]) != 64:
                    raise ValueError("invalid confirmation digest")
                if any(character not in "0123456789abcdef" for character in command["confirmation_digest"]):
                    raise ValueError("invalid confirmation digest")
                if type(command["user_id"]) is not int or type(command["chat_id"]) is not int:
                    raise ValueError("invalid Telegram identity")
                if command.get("state") not in {"PREPARED", "ACTIVE", "COMPLETED", "ABANDONED", "UNRESOLVED"}:
                    raise ValueError("invalid command state")
                for ticket_id, ticket in command["tickets"].items():
                    if not isinstance(ticket_id, str) or not ticket_id.isdigit() or int(ticket_id) <= 0:
                        raise ValueError("invalid ticket key")
                    if not isinstance(ticket, dict) or ticket.get("state") not in (
                        FINAL_TICKET_STATES | {"PREPARED", "DISPATCHING"}
                    ):
                        raise ValueError("invalid ticket state")
                    required_ticket_fields = {
                        "position_id", "symbol", "direction", "volume", "origin",
                        "requested_volume", "planned_volume", "requested_percentage",
                        "state", "evidence", "verified_closed_volume",
                    }
                    if not required_ticket_fields.issubset(ticket):
                        raise ValueError("missing ticket fields")
                    ticket.setdefault("be_state", "NOT_APPLICABLE")
                    ticket.setdefault("planned_stop_loss", None)
                    ticket.setdefault("verified_stop_loss", None)
                    ticket.setdefault("planned_protection_kind", "SL" if ticket.get("planned_stop_loss") else None)
                    ticket.setdefault("planned_protection_value", ticket.get("planned_stop_loss"))
                    ticket.setdefault("verified_protection_value", ticket.get("verified_stop_loss"))
                    ticket.setdefault("be_evidence", None)
                    if ticket["be_state"] not in FINAL_BE_STATES | {"PREPARED", "BE_DISPATCHING"}:
                        raise ValueError("invalid BE ticket state")
                    if not isinstance(ticket["be_evidence"], (str, type(None))):
                        raise ValueError("invalid BE evidence")
                    for be_field in (
                        "planned_stop_loss", "verified_stop_loss", "planned_protection_value",
                        "verified_protection_value",
                    ):
                        be_value = ticket[be_field]
                        if be_value is not None and (
                            not isinstance(be_value, str) or not Decimal(be_value).is_finite()
                        ):
                            raise ValueError("invalid BE stop price")
                    if ticket["planned_protection_kind"] not in {None, "SL", "TP"}:
                        raise ValueError("invalid protective-level kind")
                    if ticket["direction"] not in {"BUY", "SELL"} or ticket["origin"] not in {
                        "manual", "ea", "ambiguous"
                    }:
                        raise ValueError("invalid ticket identity")
                    if not isinstance(ticket["symbol"], str) or ticket["symbol"] != command["symbol"]:
                        raise ValueError("ticket symbol does not match command")
                    if ticket["position_id"] is not None and (
                        type(ticket["position_id"]) is not int or ticket["position_id"] <= 0
                    ):
                        raise ValueError("invalid stable position identifier")
                    if not isinstance(ticket["evidence"], (str, type(None))):
                        raise ValueError("invalid ticket evidence")
                    decimals: dict[str, Decimal | None] = {}
                    for field in (
                        "volume", "requested_volume", "planned_volume",
                        "requested_percentage", "verified_closed_volume",
                    ):
                        value = ticket[field]
                        if value is None and field in {
                            "requested_volume", "planned_volume", "verified_closed_volume"
                        }:
                            decimals[field] = None
                            continue
                        if not isinstance(value, str):
                            raise ValueError("invalid ticket decimal")
                        parsed = Decimal(value)
                        if not parsed.is_finite():
                            raise ValueError("invalid ticket decimal")
                        decimals[field] = parsed
                    if decimals["volume"] is None or decimals["volume"] <= 0:
                        raise ValueError("invalid original volume")
                    if not Decimal("0") <= decimals["requested_percentage"] <= Decimal("100"):
                        raise ValueError("invalid requested percentage")
                    for field in ("requested_volume", "planned_volume", "verified_closed_volume"):
                        value = decimals[field]
                        if value is not None and value < 0:
                            raise ValueError("negative ticket volume")
                    if decimals["requested_volume"] is not None and decimals["requested_volume"] > decimals["volume"]:
                        raise ValueError("requested volume exceeds original volume")
                    if decimals["planned_volume"] is not None and decimals["planned_volume"] > decimals["volume"]:
                        raise ValueError("planned volume exceeds original volume")
                    if (
                        decimals["verified_closed_volume"] is not None
                        and decimals["planned_volume"] is not None
                        and decimals["verified_closed_volume"] > decimals["planned_volume"]
                    ):
                        raise ValueError("verified volume exceeds planned volume")
        except (TypeError, ValueError, ArithmeticError):
            self._blocked_reason = "corrupt or unsupported"
            return
        self._data = loaded

    def _recover_after_restart(self) -> None:
        changed = False
        for command in self._data["commands"].values():
            records = tuple(command["tickets"].values())
            dispatching = [record for record in records if record["state"] == "DISPATCHING"]
            prepared = [record for record in records if record["state"] == "PREPARED"]
            be_dispatching = [record for record in records if record.get("be_state") == "BE_DISPATCHING"]
            be_prepared = [record for record in records if record.get("be_state") == "PREPARED"]
            if dispatching or be_dispatching:
                for record in dispatching:
                    record["state"] = "UNRESOLVED"
                    record["evidence"] = "process restarted after dispatch intent; no action-correlated result recorded"
                for record in be_dispatching:
                    record["be_state"] = "UNRESOLVED"
                    kind = record.get("planned_protection_kind") or "protective-level"
                    record["be_evidence"] = f"process restarted after {kind} dispatch intent; outcome not recorded"
                for record in prepared:
                    record["state"] = "NOT_PROCESSED"
                    record["evidence"] = "not dispatched before process restart"
                for record in be_prepared:
                    record["be_state"] = "NOT_PROCESSED"
                    record["be_evidence"] = "approval was not resumed after process restart"
                command["state"] = "UNRESOLVED"
                changed = True
            elif prepared or be_prepared:
                for record in prepared:
                    record["state"] = "NOT_PROCESSED"
                    record["evidence"] = "approval was not resumed after process restart"
                for record in be_prepared:
                    record["be_state"] = "NOT_PROCESSED"
                    record["be_evidence"] = "approval was not resumed after process restart"
                command["state"] = "ABANDONED"
                changed = True
            elif command["state"] in {"PREPARED", "ACTIVE"}:
                states = {record["state"] for record in records}
                if "UNRESOLVED" in states:
                    command["state"] = "UNRESOLVED"
                else:
                    command["state"] = "ABANDONED" if "NOT_PROCESSED" in states else "COMPLETED"
                changed = True
        if changed:
            try:
                self._persist()
            except CloseJournalError:
                self._blocked_reason = "unwritable during startup recovery"

    def _ensure_writable(self, *, current_action_id: str | None = None) -> None:
        if self._blocked_reason is not None:
            raise CloseJournalError("close recovery journal is blocked")
        for action_id, command in self._data["commands"].items():
            if command["state"] == "UNRESOLVED" or any(
                ticket["state"] in {"DISPATCHING", "UNRESOLVED"}
                or ticket.get("be_state") in {"BE_DISPATCHING", "UNRESOLVED"}
                for ticket in command["tickets"].values()
            ):
                raise CloseJournalError("an earlier simulated close requires reconciliation")
            if action_id != current_action_id and command["state"] in {"PREPARED", "ACTIVE"}:
                raise CloseJournalError("an earlier simulated close command is incomplete")

    def _command(self, action_id: str) -> dict[str, Any]:
        try:
            return self._data["commands"][action_id]
        except KeyError as error:
            raise CloseJournalError("recovery command was not found") from error

    @staticmethod
    def _ticket(command: dict[str, Any], ticket: int) -> dict[str, Any]:
        try:
            return command["tickets"][str(ticket)]
        except KeyError as error:
            raise CloseJournalError("recovery ticket was not found") from error

    def _persist(self) -> None:
        temporary_path: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent,
                prefix=f".{self.path.name}.", suffix=".tmp", delete=False,
            ) as temporary:
                temporary_path = temporary.name
                json.dump(self._data, temporary, sort_keys=True, separators=(",", ":"))
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, self.path)
            temporary_path = None
            if os.name == "posix":
                directory_fd = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        except (OSError, TypeError, ValueError) as error:
            self._blocked_reason = "unwritable"
            raise CloseJournalError("close recovery journal could not be persisted") from error
        finally:
            if temporary_path and os.path.exists(temporary_path):
                try:
                    os.unlink(temporary_path)
                except OSError:
                    pass


def _decimal_or_none(value: Decimal | None) -> str | None:
    return None if value is None else str(value)
