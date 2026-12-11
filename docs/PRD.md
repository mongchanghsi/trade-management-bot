# Product Requirements Document

## Vision and problem

Provide an explicitly authorized Telegram control surface for managing already-open XAUUSD positions in MT5. The user needs a quick, auditable way to inspect, protect, partially reduce, or close existing exposure without creating new exposure.

## Target user

One owner/operator identified by Telegram numeric user ID. The initial deployment supports one configured MT5 account per process/environment.

## Goals

- Accurate fresh status for XAUUSD positions.
- Confirmed stop-to-cost, partial-close, and full-close operations.
- Fail closed on identity, market, data, connectivity, broker-constraint, or verification uncertainty.
- Isolated demo/UAT and live/production execution environments.

## Non-goals

Other symbols, entries, pending orders, signals, strategies, copy trading, multiple brokers, dashboard, REST API, database, analytics, and general user management.

## Functional requirements

1. Authorization: allow only configured user IDs in private chats; reject groups and all other users. Authorization occurs inside each application handler/service boundary.
2. Status: an allowlisted user in a private chat receives an immediate read-only response to `/status`. Do not show a prompt or inline confirmation buttons. Fetch one fresh MT5 snapshot and show all open positions whose symbol exactly equals the configured broker symbol. Display a single symbol/count header and, per position, direction, lot size, entry price, SL, TP, and floating P/L. Render unavailable display values explicitly and preserve numeric zero. Keep ticket, current price, commission, and swap in the underlying position snapshot for non-STATUS flows, but omit them from the STATUS presentation. Distinguish a successful empty result from MT5 unavailable/error. Reject stale STATUS confirmation callbacks without reading or disclosing position data.
3. Management: implement the seven operations in `TRADE_MANAGEMENT_RULES.md` only.
4. All close and breakeven mutations require explicit confirmation. Their previews bind user, authorized private chat, environment, account, action, expiry, and a fixed set of previewed positions with their relevant state and intended volumes. Any change to account/environment, symbol, ticket/position identifier, direction, volume, SL, TP, relevant broker constraints, or eligibility invalidates that ticket; positions opened after preview are excluded and require a new preview and confirmation.
5. Partial close is evaluated per position. Report broker-valid requested and actual volume and actual percentage. A failed position does not prevent independent eligible positions from being processed.
6. Each position action is verified from fresh MT5 data. An unknown result is reported as unknown and never blindly retried.
7. Log request, confirmation, actor, environment, account identity, selected tickets, outcomes, verification, and errors without secrets.
8. Separate read eligibility from mutation eligibility: STATUS includes manual and EA-opened positions for the exact symbol. Owner approved UAT mutation of manual and EA positions only when origin is reliably identified. Unknown origin is excluded with a per-ticket reason. Broker validation of the `POSITION_REASON` mapping remains pending.

## Non-functional requirements

- Safety: narrow MT5 capability surface and no order-entry API.
- Correctness: Decimal-based volume math, symbol metadata checks, immutable request intent, fresh preconditions and postconditions.
- Availability: a disconnected or identity-mismatched terminal blocks all mutations.
- Auditability: local structured logs, rotation/retention policy configurable per environment.
- Maintainability: Python 3.13, type hints, PEP 8, small modules, pinned dependencies, pytest.
- Isolation: UAT can only connect to configured demo identity; production can only connect to configured live identity.

## User journeys

1. User sends `/status` or `STATUS`; bot authorizes the private user, performs one fresh read, and immediately displays exact-symbol positions, an empty result, or an unavailable error distinctly. No confirmation is required.
2. User selects a mutating operation via command or inline button; bot reads positions and displays a preview; user confirms; service re-reads and validates, executes permitted action(s), independently verifies each result, and reports outcomes.
3. If preconditions or confirmation expiry fail, no MT5 mutation occurs; bot explains that a fresh preview is needed.
4. In local mock mode, an allowlisted private user sends `/start` to receive a reusable Position Actions inline keyboard. `/status` remains immediate and has no keyboard. A supported action tap reauthorizes and reads fresh positions before creating a separate Confirm/Cancel preview; it never edits or removes the panel.

## Commands

Commands include `/status`, `/be_now`, `/basket_be`, `/sl <price>`, `/calc <signed_amount>`, `/risk`, `/close_30_be`, `/close_half_be`, `/close_third`, `/close_half`, `/close_all`, `/tp`, and `/settings`. `/close_30_be` requests precisely 30% before volume-step rounding, distinct from standalone one-third `/close_third`; `/close_third_be` is redirect-only. STATUS, CALC, and RISK read immediately after authorization; stop/close changes require explicit confirmation. Mutation confirmation is one-time and bound to the user, private chat, environment, account, action, and fixed preview manifest until expiry. Local writes remain mock-only. UAT command wiring for `/tp` batch, `/sl`, BE NOW, CLOSE ALL, CLOSE 1/3 and CLOSE 1/2 is offline-verified; Windows demo acceptance remains pending. Basket and compound cost-adjusted BE remain blocked for MT5. Production writes have an explicit opt-in setting defaulted false and remain disabled by default.

`/start` and `/status` attach the reusable persistent Reply Keyboard to the final immediate summary for allowlisted private chats in local mock and configured UAT/production MT5 modes. The four rows are CLOSE ALL / CLOSE 1/3 / CLOSE 1/2; BE NOW / BASKET BE; 30% + BE / 50% + BE; and RISK. Buttons remain visible when their broker action is guarded, so a tap returns the current specific block reason. `/risk` and RISK use the same read-only handler. `/tp` and `/settings` remain commands, not panel buttons. Each action tap rechecks authorization and availability; enabled mutations create a separate Confirm/Cancel preview, and the panel remains unchanged. Local Basket BE rejects mixed BUY/SELL positions; broker Basket BE and compound BE remain blocked pending cost evidence. BE NOW targets exact entry per ticket without costs. Production writes remain disabled by default.

`/settings` is available to allowlisted private users and displays each user's TP1/TP2/TP3 percentage split. The default is 50/30/20; editing requires three positive whole numbers totaling 100, with reset to default. Saved splits persist by Telegram user ID in a local settings file. `/tp <TP1> <TP2> <TP3>` assigns exact-symbol whole tickets using the saved split and previews the fixed ticket/target map; local confirmation updates only simulator state and UAT confirmation dispatches only through the ticket-targeted executor while preserving SL. `/tp_single` remains local plan-only. `/sl <price>` creates a confirmed shared SL preview, preserving TP. UAT writes have offline handler/fake-binding integration evidence only; real demo acceptance and production release remain pending. Broker-backed `/calc` uses order_calc_profit plus known swap and explicitly excludes unavailable commission/fees; `/risk` fails unavailable where account-wide exposure or margin behavior cannot be modeled.

## Acceptance criteria

- Unauthorized users and all group chats cause no MT5 calls.
- Tests prove the application adapter has no open-order, pending-order, TP-modification, or signal capability.
- STATUS performs one fresh exact-symbol read immediately for an allowlisted private user and exposes no positions on unauthorized paths or stale legacy callbacks.
- Every close and breakeven mutation requires an unexpired one-time confirmation tied to the actor, private chat, environment, account, action, and fixed preview manifest.
- Replayed Telegram updates are rejected across restart via a command-only update cursor; cursor failure stops update processing. A command lost after cursor persistence requires a newly issued command and fresh confirmation.
- Replayed Telegram update IDs cannot redispatch commands, including after restart; persist a narrow command/update cursor separate from position state and the mutation recovery journal. Mutation confirmation tokens are one-time and invalidated at process restart; STATUS has no confirmation token. An atomic local write-ahead intent/outcome journal is required before enabling mutations; if it cannot be safely persisted, mutations are disabled. No position database is maintained.
- Broker-invalid partial volumes or insufficient remainder are rejected, not silently rounded into unsafe outcomes.
- Every operation result is independently verified; uncertain results are not retried automatically.
- Account login, server, company, trade mode, and environment expectations are checked at startup and before mutation.
- No automated test touches a real MT5 terminal/account.

## Roadmap and future

See [Roadmap](ROADMAP.md). Future symbols or account models require explicit requirements and new review; they are not enabled by configuration alone.

