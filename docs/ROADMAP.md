# Implementation Roadmap

## Phase 0 — Documentation foundation (complete after independent review)

Deliverable: aligned requirements, documented owner-pending policies and later-phase gates, repository agent instructions, and independent reviews recorded. Historical Phase 0 exit policy required confirmation for all seven operations. Current behavior is superseded by ADR-014: STATUS is authorized and immediate; mutation operations remain explicitly confirmed. Read and mutation eligibility remain separate; replay/recovery and compound outcomes are specified. No application code, test scaffolding, CI, or broker UAT was part of Phase 0.

## Phase 1 — Initial confirmed mock STATUS slice (historical; behavior superseded)

Defaults: 60-second expiry, invalid at the expiry boundary and after restart; prompt `View open positions for {symbol} in {environment}? This request expires in 60 seconds.`; buttons `Confirm` and `Cancel`; fictional default symbol `MOCK_GOLD` and simulated output label.

Deliverables: exact STATUS command and authorization; confirmed prompt with no position data; mock-only fresh STATUS read, exact fictional symbol filtering, positions/empty/unavailable response; narrow Telegram update cursor; cancellation, expiry, unauthorized, group and replay rejection tests, including restart invalidation. Other six action handlers remain unavailable. No trading methods, real adapter, durable mutation journal, CI or deployment. Verification: `./.venv/bin/python -m pytest -q` passed 18 tests on Python 3.12; independent QA/Safety review found no high-severity issue and its low output-size finding was fixed by splitting messages below Telegram's text limit. This is offline synthetic-handler verification only; no live Telegram or Windows demo verification.

Current STATUS behavior was changed by ADR-014: immediate authorized private read with no confirmation; stale legacy STATUS callbacks do not read. The current local mock default contains three fixtures, with `TRADE_MANAGER_MOCK_SCENARIO=single` preserving the original fixture. Latest handler verification is recorded in [Testing Strategy](TESTING_STRATEGY.md).

## Phase 2 — Read-only Windows MT5 adapter and STATUS (adapter complete; demo acceptance pending)

Deliverables: optional MetaTrader5 dependency, explicit provider selection, configured terminal/account/data-path/build guard, exact-symbol and position reads, safe status mapping, fake-binding adapter tests, and Windows demo checklist. Historical verification: `./.venv/bin/python -m pytest -q` passed 36 tests on Python 3.12.3. Independent MT5 domain and QA/Safety reviews completed, findings addressed, and review recorded. The target-runtime migration to Python 3.13 is recorded below. Windows demo acceptance remains pending because no VPS, broker details, demo account, or terminal build evidence is present. No mutation is implemented.

### Phase 2.1 Windows demo acceptance attempt — 2026-11-22

Status: **pending; execution environment unavailable**. This dated record predates the Python 3.13 migration. The session was macOS 15.5 ARM64, not the intended Windows VPS. Python 3.11 was not installed; the MetaTrader5 package and MT5 terminal were not installed/configured; no local `.env` or UAT Telegram configuration was present. Offline suite on Python 3.12.3: 36 passed. Host-local synthetic cursor/restart checks: 3 passed. No MT5 or Telegram connection was attempted. No code changes were made. See the dated Phase 2.1 acceptance record in `docs/TESTING_STRATEGY.md` and independent evidence review in `docs/REVIEW_LOG.md`.

### Python 3.13 runtime migration — complete; Windows acceptance unchanged

The target runtime is now Python 3.13, superseding Python 3.11. A separate `.venv313` was created with CPython 3.13.9; `./.venv313/bin/python -m pip install -e '.[dev]'` succeeded and `./.venv313/bin/python -m pytest -q` passed all 36 tests. `.venv` was preserved. PyPI wheel availability for the pinned MetaTrader5 `cp313-win_amd64` package was checked. Windows package installation, terminal compatibility, Windows demo UAT, and live Telegram delivery remain pending.

### Phase 2 Windows acceptance resume attempt — 2026-11-22

Status: **pending; intended host unavailable in this session**. Host evidence: `uname -s` → `Darwin`; `uname -m` → `arm64`; `python3.13 --version` → Python 3.13.9; `command -v py` returned exit 1. No Windows venv, pinned MetaTrader5 Windows package installation, MT5 terminal, private demo configuration, Windows cursor check, or live Telegram check was available or attempted. Existing macOS Python 3.13.9 offline baseline remains 36 passing tests. See the matching acceptance table in `docs/TESTING_STRATEGY.md`. Next action is to run the documented checklist on the intended Windows x64 UAT host; no production/live connection is required or permitted for this acceptance.

## Phase 3A — Mock-only close previews and confirmation validation (implemented; offline only)

Deliverables: per-ticket Decimal planning for `/close_third`, `/close_half`, `/close_all`; fixture-only min/max/step rules; manual/EA/ambiguous origin eligibility test fixtures; one-time fixed-manifest preview confirmation; fresh simulated-state validation; newly added positions excluded; no execution interface. Verification: full offline suite has 60 passing tests under `.venv313` / Python 3.13.9 after independent QA/Safety review. No MT5 or Telegram connection was made. This phase does not resolve the owner-pending manual-only mutation policy and does not authorize real closes.

## Phase 3B — In-memory simulated close execution and verification (implemented; offline only)

Deliverables: stateful simulator separated from `PositionProvider` and the read-only MT5 adapter; simulated full fill, short fill, rejection, uncertain-before-change and uncertain-after-change fixtures; result verification against a fresh provider snapshot; updated STATUS view; no retry on short or uncertain outcomes; batch halt after uncertainty. Verification: full offline Python 3.13 suite passes 69 tests; Telegram HTTP calls are blocked by the test harness; independent QA/Safety findings were corrected and re-reviewed. This updates in-memory synthetic positions only and places no real trade. Windows demo, Windows cursor and live Telegram verdicts remain pending.

## Phase 3C — Durable recovery and replay protection for mock closes (implemented; offline only)

Deliverables: an atomic local command/recovery journal separate from the Telegram update cursor and position provider; durable `PREPARED` and per-ticket `DISPATCHING` intents before simulator handoff; persisted verified/partial/rejected/unresolved results; startup abandonment of never-dispatched prepared approvals; unresolved/corrupt journal close blocking while STATUS remains available; completed action replay rejection. Verification: full offline Python 3.13 suite passes 78 tests, including temporary-file restart and write/corruption fault injection, malformed semantic JSON, action-ID validation and inconsistent command-level unresolved-state checks. Independent QA/Safety review found no route to MT5 writes; its schema-validation and command-state blocking findings were corrected and regression-tested. This is simulated process-restart evidence on macOS, not Windows durability or broker reconciliation. A fresh volume change alone never resolves a dispatching entry.

Recovery evidence: a recorded `VERIFIED`, `PARTIAL`, or `REJECTED` ticket contains the action-bound simulator result and matching fresh fixture check. `PREPARED` with no `DISPATCHING` transition is safely abandoned and requires new confirmation. A `DISPATCHING` record without a persisted result becomes `UNRESOLVED` and blocks new simulated closes. It can be resolved only with action-correlated simulator evidence that matches the original intent and authoritative post-state; this mock simulator currently has no separate durable receipt for that crash window, so it remains blocked for operator reconciliation. Phase 3C has no journal-clearing interface; do not clear an entry from a volume delta alone. Future broker execution additionally requires correlated synchronized deal history and fresh position evidence under the Phase 3D design.

## Phase 3D — Demo-gated volume execution (not started)

Deliverables: Decimal volume rules; confirmed CLOSE 1/3, CLOSE 1/2, CLOSE ALL with per-ticket verification and uncertainty handling. Prerequisites: owner approves manual-only scope; reliable position-origin evidence; hedging demo close validation. Netting mutations remain disabled unless separately proven safe. Exit: broker-specific UAT and independent QA/domain reviews.

## Phase 4A — Cost-adjusted breakeven specification (complete)

Deliverables: [Phase 4A Breakeven Specification](PHASE_4A_BREAKEVEN_SPEC.md), reconciled trade/technical/safety rules, official MetaQuotes references, fictional worked examples, future mock fixture contract and acceptance matrix, and independent MT5/domain plus QA/Safety reviews. Documentation and review completed. Phase 4B owner decisions are now approved for mock fixtures only; those approvals do not authorize broker-backed reads or writes.

## Phase 4B — Mock-only breakeven calculator and compound acceptance (implemented; offline only)

Approved mock policies: remaining-position target excluding realized earlier P/L; one authoritative fixture snapshot of signed remaining-volume entry commission, fees and swap; explicit fictional exit tariffs; account-currency costs only; missing required cost blocks BE; existing SL required; no loosening; 5-second injected-clock quote-age test threshold with missing/future/stale rejection. Production quote threshold and timestamp authority remain pending. Exact stop-level equality is accepted and exact freeze-distance equality is rejected by the deterministic fixture convention only; neither convention is a broker claim.

Deliverables: typed deterministic calculator; BE NOW and both compound commands through the existing confirmation, simulator and journal; final BE NOW input equality check against the approved plan; fresh remainder recalculation after verified intended closes; manual-origin revalidation; per-leg reporting and fresh state verification. The focused command-mapping follow-up found and corrected the 30% compound action's one-third fraction and command name; `/close_30_be` now uses `0.30`, while `/close_third` remains one-third. The full offline suite passed 119 tests on CPython 3.13.9. Independent MT5/domain and QA/Safety reviews found approval drift, missing finite-policy validation, missing handler coverage, final origin revalidation gaps, and missing explicit BE-not-attempted reporting for uncertain or unpersisted close outcomes; corrections and regression coverage are recorded in `REVIEW_LOG.md`. This evidence is synthetic macOS handler verification only. The MT5 adapter remains read-only, and all BE behavior is unavailable in `mt5-demo` mode.

### Local mock TP ladder and per-user split settings — implemented; offline only

`/settings` reads/writes a per-Telegram-user 50/30/20 default split using an atomic local JSON settings file; Edit, Reset, validation, and Cancel are private-chat allowlist protected. The reusable local mock Position Actions panel is opened by `/start`; `/status` has no action keyboard. `/tp` is a command, not a panel row. `/tp TP1 TP2 TP3` assigns each eligible whole ticket on the single inferred side to exactly one target, optimizing total absolute lot difference from the saved split with a deterministic ticket/target tie-break. Mixed-side baskets are rejected without a side picker. Ticket ineligibility reasons, empty targets and split mismatch are shown in one confirmed grouped preview. `/tp` offers guided batch assignment or the separately named single-ticket ladder; `/tp_single` directly opens the latter. Batch confirmation binds assignments, volumes, current TPs, target prices and split, revalidates the fixed ticket set, and excludes positions added later. No price monitoring, close dispatch, TP modification, MT5 call, or production ladder is introduced. Offline acceptance is tracked in `tests/test_tp_ladder.py`; broker acceptance and live Telegram delivery remain pending and are not needed for this mock-only slice.

### Reusable mock Position Actions panel — implemented; offline only

`/start` posts a reusable inline keyboard only for an allowlisted private user when mock action flows are enabled. Rows are CLOSE ALL / CLOSE 1/3 / CLOSE 1/2; BE NOW / BASKET BE; and 30% + BE / 50% + BE. `/status` remains an immediate fresh read with no buttons; `/tp` and `/settings` remain commands outside the panel. Each action tap reauthorizes; supported actions make a fresh exact-symbol read and post a separate preview or guided flow, leaving the panel message intact. If there are no exact-symbol positions, action taps return a short no-eligible response. BASKET BE rejects mixed-side baskets, otherwise previews one shared remaining-position target from combined estimated P/L and configured mock costs. It rejects unavailable cost/quote inputs or any required stop preflight failure. Confirmation binds the full basket and revalidates membership, state and target before journaled SL-only simulation. Offline handler acceptance is recorded in `REVIEW_LOG.md`; no live Telegram verification or MT5 write is implied.

### Mock shared-stop and account-price estimates — implemented; offline only

Standalone `/be_now` targets each ticket's exact entry price without costs; the two compound commands retain their cost-adjusted per-ticket BE contract. `/basket_be` computes one shared same-side target for the full exact-symbol basket, including configured remaining-position costs; mixed sides, missing inputs, or a failed required stop preflight reject the entire preview. `/sl <price>` is a separately confirmed mock shared-stop plan; it preserves TP, skips stops that would be loosened, and revalidates the exact basket before simulated updates. `/calc <signed_amount>` and `/risk` are immediate, authorized, read-only mock estimates. The fictional risk snapshot uses equity 1000 USD, used margin 1000 USD, a 50% equity/used-margin margin-call threshold, fixed used margin and explicitly zero other exposure; it does not estimate stop-out. Current acceptance is recorded in `TESTING_STRATEGY.md`. No new MT5 reads or writes are enabled.

## Phase 4C — Broker evidence collection and any real BE capability (checklist reviewed; evidence pending)

The read-only collection procedure is in [Phase 4C Windows demo broker-evidence checklist](DEPLOYMENT.md#phase-4c-windows-demo-broker-evidence-checklist-read-only-collection). The sequence is gated: first pass and review the applicable Phase 2 Windows read-only checklist; then collect available existing-position/history and broker-specification evidence. Use only the isolated UAT demo account and existing data. No account/position creation, close, SL change, TP change, or service connection is part of the checklist. Windows cursor and live Telegram acceptance remain separate verdicts.

Blockers and next actions:

- **Phase 2 Windows host/demo binding:** owner supplies Windows x64 UAT host, CPython 3.13 x64, pinned MetaTrader5 package, isolated demo terminal/data path, exact symbol, account mode and private identity configuration; then complete Phase 2 checklist. Until passed, do not collect broker evidence or connect to production.
- **Remaining-volume cost attribution:** use existing demo positions and completed history, if available, to document entry commission, fees, swap scope/sign/currency and whether historical charges can be attributed to the remaining volume without overlap. If the necessary history is absent or ambiguous, record pending. For application-level deal data, owner must separately approve `history_deals_get(position=POSITION_IDENTIFIER)`; even then completeness/allocation remain broker-evidence questions.
- **Exit tariff and currency:** obtain exact-account-type XAUUSD exit tariff and account/cost currency facts from broker schedule/existing history. Any non-account-currency conversion source, rate side, timing and rounding remain owner decisions. Missing required costs keep BE unavailable.
- **Profit estimate and quote data:** owner approval is required before adding `order_calc_profit(...)`. Current adapter does not expose it, account currency, `symbol_info_tick`, or quote timestamp. Quote and symbol-specification reads are within the documented read categories but need a reviewed adapter implementation; no such new method was added here. Current five-second quote age is fixture-only. Decide production timestamp authority/freshness threshold before a broker-backed BE implementation.
- **Tick/stop/freeze configuration:** observe exact-symbol tick size, point, digits and stop/freeze properties from the terminal specification. Current adapter only verifies exact symbol availability and does not expose those properties. Observations do not prove server-side boundary acceptance.
- **SL server behavior:** separately authorized UAT demo mutation is required to prove stop acceptance, SL-only behavior, TP preservation and fresh verification. This is intentionally pending and outside the evidence-only session. Netting mutations stay disabled; hedging mutation requires its own approval and demo proof. No BE write is enabled until all approvals, evidence, recovery design and independent release review pass.
- **Position eligibility:** real manual-only mutation approval and reliable origin evidence remain a Phase 3D gate; mock manual fixtures do not satisfy it.

Exit for the documentation/evidence-collection milestone: Phase 2 checklist reviewed and passed; each evidence row has sanitized ID plus `Pass`, `Fail`, or `Pending`; unresolved owner decisions and broker gaps are listed; cursor and Telegram results remain separately recorded. This milestone does not itself authorize MT5 history/profit reads, any order/SL operation, or BE enablement.

## Phase 5 — UAT operations and deployment automation

Deliverables: dedicated demo process/bot, protected `uat` CI and deployment, monitoring/recovery rehearsal, documented evidence. Exit: UAT acceptance criteria satisfied.

## Phase 6 — Production readiness

Deliverables: reviewed promotion from `uat` to `master`, protected approval-gated deployment, live identity validation, runbook, rollback rehearsal. Exit: all release criteria and explicit production approval gate satisfied.

Each substantial implementation follows implement → automated tests → independent specialist review → fix → tests again → doc update → review-log entry. MT5 facts are checked against MetaQuotes primary docs.

## Open decision phase mapping

- Confirmation duration, UI copy, fixture symbol and expiry/replay policy → accepted for Phase 1.
- Actual broker symbol, demo login/server/account mode, terminal executable/data path/build and Python 3.13 Windows host → Phase 2 Windows demo acceptance (implementation complete; acceptance pending).
- Manual-only mutation scope owner approval and origin evidence; hedging close proof → Phase 3D; simulator fixtures alone do not resolve any live eligibility policy.
- Remaining-volume cost provenance completeness and correct explicit post-close fixture snapshots → Phase 4B mock acceptance maintenance; fixture behavior is verified but broker allocation is not.
- Phase 4C evidence: Phase 2 Windows read-only demo acceptance first; then existing-history cost attribution, exit tariff, account currency/conversion, exact quote/timestamp and symbol specification observations → Phase 4C checklist; pending Windows host and broker fixtures.
- Owner approval for `history_deals_get` / `order_calc_profit`, production quote-age/timestamp policy, any new quote/spec read not already exposed, conversion, stop/freeze server boundary, and any SL mutation → Phase 4C or later reviewed implementation; real BE remains blocked until broker evidence and separately approved UAT mutation gates.

## MT5 write executor foundation — partial; command integration blocked

Added `MT5TradeExecutor` with ticket-bound reducing closes, SL-only and TP-only SLTP request construction, fresh identity/position/quote/specification checks, `order_check`, order-ticket-correlated close-deal verification, fresh position verification, durable per-ticket dispatch/outcome recording, and hedging-only enforcement. Fake-binding tests cover request shape, partial/full reduction, preserved protection, preflight rejection, uncertain/nonterminal outcomes and prod-off default. No actual MT5 Telegram handler uses this executor. Local `/tp` batch confirmation now applies TP values only to the in-memory fixture and journal; its single-ticket ladder remains plan-only. UAT and production command writes remain unavailable. No Windows or broker write test has been run.

### Next implementation gate: integrate close, BE NOW, SL and TP command paths

Prerequisites: complete Phase 2 Windows demo read-only acceptance; provide exact demo symbol/specification and quote timestamp evidence; review the real write journal contract on Windows; resolve position-origin eligibility; validate broker filling mode and stop/freeze semantics. Integrate command handlers so they use broker volume rules and the same one-time confirmation, fixed ticket manifest, journal and result reporting. Keep basket/compound cost-adjusted BE unavailable until remaining-volume cost attribution is approved and demonstrated. Run each action in separately authorized demo UAT, one at a time, with an existing owner-selected position and reconcile order/deal evidence and post-state. Do not set production opt-in until all action-specific UAT outcomes and independent reviews pass.

Production gate: `TRADE_MANAGER_PROD_WRITES_ENABLED` defaults false. Enabling it is not authorized by this code task and has no effect while command integration is absent. Require separately reviewed owner approval after the UAT matrix passes. Netting/exchange remain disabled.
- Service manager, deployment pull agent, artifact integrity, logs/alerts → Phase 5.

