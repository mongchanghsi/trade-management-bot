# Decisions and ADR Log

This index records the initial requirements baseline. New material decisions should be added as numbered ADRs with context, options, decision, consequences, and status.

## ADR-001: Trade-management-only scope — Accepted

Only retrieval, SL modification on an existing position, and partial/full close are allowed. No order-entry or pending-order capability. Reason: strict risk boundary.

## ADR-002: Single Python process, no trading-state database — Accepted

Use one process per environment and MT5 as source of truth; no duplicate position database. A minimal protected write-ahead action journal and restart-invalidated confirmations support safety/audit, but never become a positions database.

## ADR-003: Windows MT5 execution; Mac uses mocks — Accepted pending compatibility validation

Official integration connects Python to a running/launchable MT5 terminal. macOS support is unverified; live adapter stays Windows-only.

## ADR-004: Fail closed for uncertain breakeven inputs — Accepted

Do not invent commission, conversion, or contract economics. Disable/skip BE if costs cannot be reliably calculated and broker-validated.

## ADR-005: UAT/production isolation — Accepted

Separate account identity, terminal data path, process, credentials, bot, and logs, with explicit runtime checks. Executable path separation alone is insufficient evidence.

## ADR-006: Confirm all seven operations — Superseded by ADR-014

Historical decision: one-time expiring explicit confirmation was required for STATUS and each mutation. This requirement remains for mutations only; ADR-014 records the current STATUS behavior.

## ADR-007: Phase 1 mock STATUS defaults — Accepted

The former STATUS confirmation expired after 60 seconds, was invalid at the expiry boundary, and was process-local. Its old buttons are now rejected harmlessly without a provider read. The default configured fixture symbol is fictional `MOCK_GOLD`; output is labeled simulated. The deterministic provider is injected through the read-only `PositionProvider` protocol. The update cursor stores only the highest accepted Telegram update ID; no mutation journal or position database exists in Phase 1.

## ADR-014: Immediate STATUS and three-position local mock default — Accepted by owner

`/status` is an authorized, immediate, read-only operation. In private chat the allowlisted user gets one fresh exact-symbol read per command, with no confirmation prompt or buttons. Stale legacy STATUS callbacks are rejected without reading or disclosing positions. Close and breakeven commands continue to require explicit confirmation. This narrows operational friction without expanding the MT5 capability boundary.

The default local mock runtime uses three fictional `MOCK_GOLD` positions (0.10 BUY, 0.25 BUY, 0.40 SELL) with distinct internal tickets. `TRADE_MANAGER_MOCK_SCENARIO=single` selects the original one-position scenario. The scenario selector is effective only for the local mock provider and cannot select or configure MT5 behavior. This is synthetic local testing only; the MT5 adapter remains read-only.

## ADR-015: Mock basket BE, explicit SL, and price estimates — Accepted for mock mode only

The `/start` action panel contains only the three approved close/BE rows; `/tp` and `/settings` remain commands, and `/status` stays immediate without buttons. Standalone `/be_now` targets each position's exact entry price without costs. Compound BE remains cost-adjusted per ticket. `/basket_be` rejects mixed sides and computes one shared same-side remaining-position target from configured mock price P/L and costs; a required input or stop-preflight failure rejects the basket. Its solver is anchored to the same fresh basket liquidation quote, independent of provider ticket order. `/sl <price>` creates a confirmed shared-price SL plan, preserves TP, skips a stop that would loosen the current one, and binds approval to the exact basket state. Both use the existing mock stop simulator and recovery journal. `/calc <signed_amount>` and `/risk` are authorized immediate read-only mock estimates. The risk model is explicitly fictional: 1000 USD equity, 1000 USD used margin, margin call at 50% equity/used margin, fixed used margin, and zero other exposure. It is not stop-out. All these commands are mock-only; MT5 remains read-only. Broker economics, threshold applicability, quote policy, stop behavior, Windows acceptance and live delivery remain pending. ADR-015 supersedes the standalone BE NOW scope in ADR-013/Phase 4A for mock behavior only.

## Review-derived release gates

- Disable mutation on netting accounts until a broker-tested mechanism prevents a concurrent manual reduction from turning an opposite-side close deal into new/reversed exposure. Hedging ticket-target behavior also needs demo proof.
- Combined `30% + BE`/`50% + BE` tickets are rejected before close if BE is not preview-eligible. If BE fails after a real close, report partial completion and do not roll back by opening.
- A protected write-ahead local journal is required before each mutation; failure to persist intent blocks submission. On restart, discard pending confirmations and reconcile unresolved journal entries as observation only.
- Preview-relevant changes in ticket, stable identifier, symbol, side, volume, SL, TP, environment/account identity, or broker constraints invalidate that ticket. Read/send is not atomic.
- Partial-close actual amount requires fresh positions and deal evidence using `POSITION_IDENTIFIER`; delayed/unavailable history yields unknown, not success. Full-close verification is account-mode-specific; ticket absence alone is insufficient.

## Unresolved owner decisions and gates

### Phase 1

No unresolved Phase 1 product decisions remain. ADR-007's 60-second confirmation behavior is historical and superseded by ADR-014; the update cursor behavior remains current. The cursor policy processes serially and persists each highest update ID before dispatch/acknowledgment; a crash after persistence but before handling may drop that update, so the user issues a new command. Cursor failure stops processing. This is command transport state, not a trade journal; mock STATUS does not depend on the mutation journal.

### Phase 2

- Actual broker/server and exact XAUUSD symbol name (including suffix), account identity and mode, supported Windows terminal/package build, and demonstrated terminal data-path isolation. These are integration prerequisites, not required for mock STATUS.

### Phases 3–4 (mutation approval)

- **Owner approval required before real mutations:** proposed manual-origin-only broker position scope. STATUS remains manual + EA. Future broker mutations require reliable source evidence; ambiguous origin is excluded. Phase 3A–4B fixture-only simulator paths enforce synthetic manual origin but do not resolve or authorize the real policy.
- Keep netting mutations disabled. Hedging mutations require isolated demo evidence for ticket-targeted close/SL behavior.
- Partial-fill policy is defined conservatively: verified short fill is reported; leave SL unchanged; no automatic second close or BE under the original approval; require fresh confirmation.

### Phase 4B mock contract (owner-approved)

- Approved for synthetic fixtures: remaining-position target excluding realized prior partial-close P/L; one authoritative signed snapshot of remaining-volume entry commission, fees, and swap; explicit fictional exit tariff; account currency only; missing required cost blocks BE; existing SL required; do not loosen; injected clock and 5-second maximum quote age test policy. Post-close cost inputs must be explicit and must not be allocated again.
- The 5-second production setting and quote timestamp authority are not approved. These decisions enable mock-only behavior and do not enable BE in `mt5-demo` or authorize broker reads/writes.

### Phase 4C (broker reads and any real BE)

- **Owner approval required:** add `history_deals_get(position=POSITION_IDENTIFIER)` and `order_calc_profit(...)` as read-only MT5 capabilities beyond account/positions/symbol/quote baseline.
- **Broker evidence required:** history completeness and position-cost attribution to remaining volume; known zero/nonzero/unavailable representation; commission, fees, swap and currency conversion; profit-calculation, quote freshness, tick rounding, stop/freeze and SL-only modification behavior. BE remains disabled until independent domain review and broker validation.

## ADR-016: Narrow MT5 write executor foundation; no command enablement — Accepted for implementation, release still gated

The MT5 write boundary may contain narrowly scoped methods to reduce one existing ticket and update its SL or TP, using fixed internal request constructors. No generic `order_send` is exposed to command handlers. Closes must use the current ticket, opposite deal type, exact configured symbol, and no more than fresh current volume; SLTP must carry forward the unmodified protection value. Close outcome requires order-correlated deal history and fresh position delta; unresolved results are not retried. The executor is hedging-only and requires the recovery journal. Account/path/build/environment checks remain mandatory. Production's `TRADE_MANAGER_PROD_WRITES_ENABLED` defaults false and does not enable handlers by itself.

This ADR changes the former blanket TP prohibition: an approved TP update on an existing ticket is allowed. Local `/tp` batch plans apply the confirmed per-ticket TP map to in-memory simulator state; `/tp_single` remains plan-only. The executor was subsequently wired to UAT `/tp` in ADR-017 below. Basket and compound cost-adjusted BE remain blocked because actual cost attribution is absent. No Windows demo, broker mutation, or production write was run. MetaQuotes references and limitations are recorded in `TECHNICAL_SPECIFICATION.md`. Implementation and reviewer status are recorded in `REVIEW_LOG.md`.

## ADR-013: Phase 4B deterministic mock breakeven — Accepted for mock fixtures only

Use a typed pure calculator with a fictional injected profit model and an authoritative remaining-position cost snapshot. Signed costs use explicit known-zero, known-nonzero, or unavailable states; exit charges come from an explicit fictional tariff; amounts in another currency are rejected. Require an existing SL and preserve TP; more-protective stops are verified no-ops. The injected fixture clock accepts quote age through exactly five seconds and rejects missing, future, or older timestamps. Stop distance equality is accepted and freeze equality rejected as explicit test conventions only, not broker semantics. BE NOW is bound to the exact approved plan and fixture through its final pre-dispatch check. `/close_30_be` requests exactly 30% before volume rounding, `/close_half_be` requests 50%, and standalone `/close_third` remains one-third; the old `/close_third_be` route only redirects. Compound commands recalculate against explicit fresh post-close fixtures only after an exact intended fill is verified. Journal stop intent before simulated stop dispatch; never replay an unresolved stop. This ADR authorizes only `mock` mode; MT5 adapter remains read-only and BE commands remain disabled for demo mode. Verification: 119 offline tests on CPython 3.13.9, independent domain and QA/Safety reviews recorded in `REVIEW_LOG.md`. Windows demo, broker reconciliation, live Telegram and real position-origin eligibility remain pending.

### Phase 5

- Windows service manager, deployment pull-agent credentials/artifact integrity approach, log retention and alert destination. No CI/deployment exists yet.

The prior Product Analyst recommendation to leave STATUS unconfirmed is superseded by the latest owner instruction and the accepted ADR-006 above.

## ADR-008: Phase 1 implementation evidence — Accepted

The confirmed, mock-only STATUS slice is implemented with PTB command/callback handlers, process-local opaque confirmations, fresh injected-provider reads, exact configured-symbol filtering, redacted rotating local logs, bounded Telegram output, and a durable Telegram update cursor. `./.venv/bin/python -m pytest -q` passed 18 offline synthetic-update tests on Python 3.12. Independent QA/Safety review found no high-severity issues; its Telegram message-size finding was addressed by bounded output chunks and re-tested. This is not live Telegram, Python 3.11 runtime, Windows, MT5, or demo-account evidence.

## ADR-009: Optional read-only Windows MT5 provider — Accepted for Phase 2 (Python 3.11 target at that time)

At Phase 2 implementation time, keep the MetaTrader5 package optional and lazily imported. Runtime must explicitly select `mock` or `mt5-demo`; no fallback is permitted. `MetaTrader5==5.0.6231` was selected after a CPython 3.11 Windows x64 wheel was confirmed. ADR-010 supersedes the Python runtime target to 3.13. Require expected terminal executable/data path/build, demo login/server, expected account margin mode, and package version. Each position read is bracketed by exact identity checks; identity mismatch or API failure is unavailable and no position snapshot is returned. The adapter reads account/terminal/symbol/positions only; commission is unavailable. This does not establish compatibility with the broker's unknown terminal build. Windows demo acceptance remains pending.

## ADR-010: Migrate target runtime to Python 3.13 — Accepted

After creating an isolated Python 3.13.9 environment and successfully installing the project plus pinned offline test dependencies, the full suite passed under Python 3.13.9. Python 3.13 supersedes 3.11 as the target runtime. PyPI lists a CPython 3.13 Windows x64 wheel for the pinned `MetaTrader5==5.0.6231`; this is wheel availability only. Windows package installation and broker-terminal compatibility remain UAT gates. No dependency pins changed. Historical Python 3.11 unavailability and earlier 3.12 test results remain historical evidence.

## ADR-011: Durable journal for mock close recovery — Accepted for Phase 3C only

Persist mock simulated-close command state in a local atomic JSON file before simulator dispatch and persist per-ticket results before proceeding. Keep the Telegram update cursor and position fixture/book separate; this journal is not a position database. A restart abandons PREPARED-only work, never replays approvals, and blocks further simulated closes for unresolved DISPATCHING, unreadable, corrupt, or unsupported journal state while allowing STATUS. A fresh volume delta alone cannot prove which action ran. The current simulator has no independent durable action-correlated receipt, so dispatch-without-result remains blocked until operator reconciliation; Phase 3C does not add a clearing interface. macOS restart tests do not establish Windows durability or broker reconciliation. This decision authorizes no MT5 writes and does not resolve manual-only real position eligibility.

## ADR-017: UAT command integration and verified-origin eligibility — Accepted for UAT wiring only

Owner approves UAT mutation of existing manual and EA-opened positions when origin is reliably identified. Map `POSITION_REASON` CLIENT/MOBILE/WEB to manual and EXPERT to EA; missing or unknown values are ineligible and must be shown with a ticket-specific reason. Broker validation of this mapping remains required. Local simulator eligibility is unchanged.

Wire the normal application factory to the ticket-scoped executor in UAT for `/tp` whole-ticket batch, `/sl`, BE NOW, CLOSE ALL, CLOSE 1/3 and CLOSE 1/2. Keep `/tp_single` plan-only. BE NOW targets each ticket entry; basket and cost-adjusted compound BE stay blocked in MT5 mode until cost inputs are validated. `/status`, `/risk`, `/calc` remain read-only. Production write support stays opt-in and disabled by default. Factory rejects provider/executor/environment/account identity mismatch. Offline fake-binding handler tests are evidence of wiring only; Windows Phase 2 acceptance and each authorized demo write remain required. No real write or production connection was performed for this ADR.

## ADR-012: Proposed Phase 4A remaining-position breakeven contract — Superseded for mock scope by ADR-013

The Phase 4A specification supplied the reviewed calculation and state-transition proposal. Its mock-only policy choices were approved for Phase 4B and implemented under ADR-013. Broker-dependent behavior remains pending; this ADR does not grant real MT5 BE capability.

