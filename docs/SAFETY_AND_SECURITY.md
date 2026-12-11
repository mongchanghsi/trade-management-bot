# Safety and Security

## Explicit operation boundary

Allowed capability boundary: account/terminal, position, symbol specification, quote, and broker profit-estimate reads; ticket-targeted partial/full closure of an existing validated position; and SL/TP modification on an existing validated position. Close requests may only reduce the fresh ticket volume and use the opposite deal type. SLTP requests carry the fresh value of the unchanged protection field. `history_deals_get(ticket=order)` is used only to correlate close execution; it does not establish remaining-volume costs. `/calc` uses `order_calc_profit` plus known swap, explicitly excluding unavailable commission/fees. `/risk` fails unavailable when account-wide exposure or future margin behavior cannot be modeled.

Prohibited: opening, increasing or reversing a position; creating/modifying/canceling pending orders; close-by; trading signals; strategy execution; and generic arbitrary trade requests. The raw MetaTrader5 module is encapsulated by `MT5TradeExecutor` with only ticket close and SL/TP methods. Because MetaQuotes' `order_send` accepts generic requests, request constructors are fixed and negative tests must prove disallowed action types cannot be emitted.

The normal factory wires the executor into confirmed UAT `/tp`, `/sl`, BE NOW, and close command flows. Production executor injection requires explicit opt-in and remains disabled by default. Basket BE and cost-adjusted compound BE are blocked in MT5 mode pending broker cost evidence. Application construction rejects executor/provider/config identity mismatches. The executor requires a durable journal, verifies identity, requires a hedging account, validates symbol constraints, correlates close deals, and records per-ticket outcome state. Offline fake-binding tests do not prove Windows durability or broker execution.

Phase 3A added a mock close planner; the later UAT integration adds a separate broker path. Local simulated candidates remain manual-only. For UAT, verified manual and EA origins are both eligible; unknown/missing origin is skipped with an explicit reason. The mapping of MT5 `POSITION_REASON` to manual/EA is implemented but requires broker evidence before acceptance.

Phase 3B permits a simulated close only through a separate in-memory simulator when both provider and application configuration are explicitly mock. The simulator is not part of `PositionProvider` or the MT5 adapter. Confirmation is consumed before fresh-state validation; state mismatch prevents simulation. Every simulated dispatch is followed by a provider read. Short fills are never retried. Unknown outcomes halt the remaining batch, preserve an uncertain label, and mark later tickets unprocessed. Tests block Telegram HTTP requests. No simulated result is evidence of broker execution, and no MT5 write interface is added.

Phase 3C persists mock close command state in a local journal distinct from the Telegram cursor and simulated position book. `PREPARED` is fsynced before any dispatch; `DISPATCHING` is fsynced immediately before the simulator call. A failed pre-dispatch journal write prevents simulation. A failed result write or restart with `DISPATCHING` blocks all new simulated closes, does not replay the approval, and leaves STATUS available. `PREPARED` without dispatch is abandoned at restart; it is not resumed. Corrupt or unreadable journals fail closed for simulated closes. A fresh volume delta alone cannot resolve `DISPATCHING`; require action-correlated evidence and matching post-state. The current mock has no durable independent simulator receipt for that crash window, so operator reconciliation is required. These macOS process tests do not establish Windows durability or broker reconciliation.

## Authentication and authorization

Allowlist numeric Telegram user ID from secret/config. Require private one-to-one chats, reject group/supergroup/channel contexts, and re-check actor/chat on commands and callbacks. Telegram button visibility is not security. STATUS is read-only and requires authorization but no confirmation; it performs one fresh exact-symbol read only after authorization. Every close and breakeven mutation requires expiring, one-time confirmation. Reject legacy STATUS callbacks without reading or disclosing positions.

## Account and symbol control

At startup and before and after every STATUS read, verify terminal connection, terminal install/data paths, terminal build, account login, server, demo/real trade mode, and expected account mode against environment-specific values; discard the result on any mismatch or identity change during the read. UAT expected trade mode is demo. Before mutations are implemented, identity must also be rechecked immediately before each mutation. Check exact symbol name; do not use substring aliases. Revalidate broker metadata and volume.

## Duplicate execution and failure

Consume mutation confirmations atomically on the first valid Confirm callback, before dispatch. Cancel, expiry, user/chat/environment mismatch and process restart invalidate pending mutation confirmations. A stale STATUS callback is rejected harmlessly and never triggers a read. Persist Telegram update/callback IDs or an equivalent monotonic acknowledged-update cursor so replayed commands/callbacks are rejected across restarts. This small command-transport cursor is distinct from the mutation recovery journal. STATUS has no dependency on the durable mutation journal.

## Account mode and mutation race gate

The new MT5 executor rejects netting and exchange accounts and accepts only configured hedging mode. An opposite-side deal on netting can reverse exposure after concurrent reductions. Every operation must use an exclusive account, re-read immediately before request, and abort if ticket, direction, volume, SL, TP, or identity changed. Hedging ticket-target semantics still require demo proof.

## Environment and secrets

Separate UAT and production bot tokens, account credentials, terminal data, configs, logs and service identities. Store secrets in Windows Credential Manager/DPAPI-backed service secret storage or a managed secret store; `.env` is local-development only and ACL-restricted on VPS if used. Never log tokens/passwords. GitHub Actions receives no MT5 credentials. Deploy immutable artifacts via restricted pull mechanism where practical.

## Audit and recovery

Log all requests/results with actor, timestamp, correlation ID, environment, account identity, ticket, requested action, actual result and verification. Apply file ACLs, rotation and retention. On restart, reject outstanding mutation confirmations and reconcile pending mutation journal entries before serving mutations. STATUS performs a fresh read without confirmation. Disconnection or uncertain state disables mutation.

Audit intent must be durably written before each MT5 mutation. If post-send outcome logging fails, stop the batch, reconcile state, flag audit degradation, and do not retry.

The future mutation journal stores action/recovery state only, not positions. Persist unique action ID, confirmation consumption, environment/account, fixed position manifest, request intent and `PREPARED` state before dispatch; durably transition to `DISPATCHING` before invoking the adapter. A crash in `PREPARED` is treated as not dispatched under this ordering and abandoned; a crash in `DISPATCHING` is ambiguous and must be reconciled via fresh MT5 positions and related deal history without resending. `VERIFIED` requires action-specific fresh state/deal evidence. For a close, `NOT_APPLIED` requires unchanged fresh state and complete synchronized history with no matching deal; for SL modification, if the target SL is not observed and reliable no-effect evidence is unavailable, leave unresolved. Record actual broker partial volume as `PARTIAL`. Delayed, inconsistent, incomplete or unavailable evidence is `UNRESOLVED`, which blocks further mutations; unreadable/corrupt journal also blocks mutations. Mock STATUS does not require or write this journal.

## Negative safety tests

Assert prohibited methods do not exist on application-facing port; request builder rejects `TRADE_ACTION_PENDING`, unbound `TRADE_ACTION_DEAL`, `TRADE_ACTION_MODIFY`, `TRADE_ACTION_REMOVE`, TP changes, missing/mismatched position ticket, and wrong symbol. Unauthorized/group requests cause zero adapter calls. Duplicate confirmations cause at most one submission. Unknown results never trigger a second submission.

## Phase 4A breakeven safety contract

The mock-only calculator and simulated stop/compound paths are implemented under ADR-013 and covered by the offline suite. They use remaining-position net estimates and exclude realized P/L from prior partial closes. Unavailable commission, fees, swap, or required inputs are not zero; the calculator fails closed. Fixture costs are a single authoritative remaining-volume snapshot and are not allocated again. Cost-adjusted BE remains unavailable in MT5 flows because the configured live broker cost inputs are missing. `history_deals_get` close correlation does not prove cost allocation; `order_calc_profit` remains unapproved. Fixture quote thresholds, stop distances, and freeze rules do not establish broker behavior.

Mock tests assert side mapping, threshold selection, tick direction (long upward, short downward), and net after rounding. Existing equal/more-protective SL is a no-op; SL can only move protectively, TP must remain unchanged, and no-SL positions are ineligible. Missing/future/stale quote timestamps, invalid Bid/Ask, missing cost inputs, invalid stop distance, or a fixture freeze predicate failure result in no simulated stop change. Fixture equality conventions are test policies only.

For `30% + BE` and `50% + BE`, a close is intended only when actual verified closed volume equals the planned broker-valid rounded amount. A short fill reports actual amount, leaves current SL unchanged, skips BE, and needs a fresh preview/confirmation for any follow-up. An uncertain close follows Phase 3C: no BE, halt the batch, leave its recovery journal unresolved, and require reconciliation; volume delta is not proof. If the intended close is verified but the SL operation is rejected, report each leg separately and only say the prior SL remains if a fresh read confirms it. If SL outcome is uncertain, reconcile read-only; do not retry, do not claim unchanged SL, and halt remaining writes if uncertainty persists.

The Phase 4A/4B acceptance tests validate deterministic math and state transitions with fictional fixtures only. They do not validate commission/fee/swap attribution, currency conversion, broker profit calculation, stop/freeze acceptance, execution, or MT5 write behavior. Those require isolated Windows demo evidence and independent review. Netting remains mutation-disabled; hedging ticket-targeted SL changes still require demo proof.

