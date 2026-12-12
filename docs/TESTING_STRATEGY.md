# Testing Strategy

## Test layers

- Unit: command parsing, authorization, confirmation binding/expiry, Decimal volume rounding, stop monotonicity, breakeven solver on verified fixtures, status formatting, log redaction.
- Phase 1 implementation command: `python -m pytest -q`; all tests are offline synthetic updates and mock providers. No credentials, Telegram API, MT5 package, or Windows host are required.
- Historical Phase 1 verification: `./.venv/bin/python -m pytest -q` passed 18 tests under Python 3.12. Python 3.11 was the target at that time but was unavailable; this historical target has since been superseded by Python 3.13.
- Phase 2 fake-binding adapter coverage: identity mismatch (login, server, demo/real mode, account mode, terminal path, data path, terminal build, package version) blocks `positions_get`; changed account identity across a read discards the returned positions; initialization/read/symbol failures are unavailable; `None` is failure while empty positions are valid; exact-symbol filtering and status field mapping are covered. The adapter tests inject a fake binding and never import the optional real package.
- Historical Phase 2 verification: `./.venv/bin/python -m pytest -q` passed 36 tests on Python 3.12.3. Python 3.11 was not installed. Independent domain and QA/Safety reviews reran the fake adapter suite/full suite offline; this is not Windows or broker verification.
- Mock STATUS: one immediate fresh read per authorized private `/status`, exact-symbol filtering, and distinct positions/empty/unavailable responses. Unauthorized users, groups, malformed commands, and stale legacy callbacks produce no reads. A stale STATUS callback after restart is rejected harmlessly.
- Mutation confirmation: close and breakeven commands still reject unauthorized, canceled, expired, replayed, or wrong-context confirmations and require a valid one-time callback before simulation. Test the command update cursor separately from the mutation journal.
- Cursor crash windows: cursor-store failure before offset advancement stops update handling; crash after durable cursor write but before command handling causes that update to be skipped after restart (no MT5 read) and requires a newly issued command; crash before cursor write must not acknowledge/advance the update and any redelivery must remain harmless pending fresh confirmation.
- Application tests: strict mock `TradingPort`, simulated hedging and netting snapshots, per-ticket continuation, independent close/BE verification, duplicate callbacks, restart confirmation policy.
- Adapter contract tests: validate exact request shapes and prove prohibited trade actions cannot be constructed. Use a fake MetaTrader5 module; ordinary tests must not connect to a terminal.
- Windows integration: follow [Phase 2 Windows demo acceptance checklist](DEPLOYMENT.md#phase-2-windows-demo-acceptance-checklist): verify dedicated demo terminal/account/data path, exact symbol, immediate existing-position STATUS, empty/unavailable/recovery, and process-restart cursor behavior. This has not yet run. Live Telegram delivery is a separate check. Phase 2 permits read-only calls only. Trade behavior tests, if later authorized, only on isolated demo after explicit operator procedure, never in CI.

## Phase 2.1 acceptance execution record — 2026-11-22 (historical, before Python 3.13 migration)

| Check | Result | Sanitized evidence |
|---|---|---|
| Intended Windows UAT host | **Pending** | Current host observed as macOS 15.5 ARM64; this is not the Windows UAT host. No host credentials or identifiers were available. |
| Python 3.11 x64 availability | **Pending** | `python3.11` is not installed/available. `python3.11 -m pytest -q` did not start: shell exit 127, command not found. |
| Full offline suite on available runtime | **Pass (non-target runtime)** | Python 3.12.3; `./.venv/bin/python -m pytest -q` → 36 passed. |
| MetaTrader5 package / terminal version | **Pending** | Repository pin is `MetaTrader5==5.0.6231`. The package is not installed in this environment, and no terminal version/build could be observed. Package-to-broker-terminal compatibility is not tested. |
| UAT configuration and account identity | **Pending** | No local `.env` or MT5 runtime settings were present. Only environment-variable/key presence was checked; no credentials or account values were printed. |
| Executable, expected data path, login/server, demo mode, account mode, terminal build and exact broker symbol | **Pending** | No Windows terminal/configuration was available; no MT5 connection attempted. |
| Cross-instance data-path isolation | **Pending** | No UAT terminal path was observable and no second configured terminal instance was available for comparison. |
| Populated and empty STATUS against demo | **Pending** | No existing demo position fixture or demo account available. No position was created or changed. |
| Disconnect and recovery; fail-closed mismatch checks on Windows | **Pending** | No terminal was available. Fake-binding identity/failure tests pass in the offline suite but do not satisfy Windows acceptance. |
| Host-local confirmation/update cursor restart checks | **Pass (macOS synthetic only)** | `./.venv/bin/python -m pytest -q tests/test_status_handlers.py -k 'cursor or restart'` → 3 passed, 15 deselected. This does not verify Windows service or live Bot API behavior. |
| Live Telegram delivery | **Pending** | No UAT bot token or allowlisted Telegram user was configured; no Telegram connection attempted. |

No application files changed during this acceptance attempt. The MT5 demo acceptance and live Telegram delivery verdicts remain pending; use the checklist above only on the isolated Windows UAT host.

## Python 3.13 runtime migration verification — 2026-11-22

- Target observed: CPython **3.13.9** at `/opt/anaconda3/bin/python3.13` (macOS ARM64).
- Existing `.venv` was preserved and remains Python 3.12.3. New `.venv313` was created separately and is ignored by Git.
- Environment creation: `/opt/anaconda3/bin/python3.13 -m venv .venv313` → success.
- Offline test dependency installation: `./.venv313/bin/python -m pip install -e '.[dev]'` → success; includes project runtime dependencies plus pytest and pytest-asyncio. The Windows-only `mt5-demo` extra was not installed.
- Full suite: `./.venv313/bin/python -m pytest -q` → **36 passed** on Python 3.13.9.
- `python3.11 -m pytest -q` remains historically unrun because Python 3.11 is unavailable; Python 3.13 now supersedes it as target.
- This establishes macOS offline runtime compatibility only. The pinned MetaTrader5 CPython 3.13 Windows x64 wheel is listed on PyPI, but Windows installation and broker-terminal compatibility remain pending; Windows demo and live Telegram acceptance remain pending.

## Phase 3A mock close preview verification

- `./.venv313/bin/python -m pytest -q` → **60 passed** on the Python 3.13 target.
- Close-preview tests exercise the registered PTB command/callback handlers with synthetic updates and the mock provider. Coverage includes Decimal half-up ties, exact full-close planning, minimum remaining volume, invalid volumes, independent manual/EA/ambiguous-origin skips, authorization/group/wrong-chat rejection, consumed/duplicate/expired confirmations, identity/side/volume/origin invalidation, added-ticket exclusion, malformed duplicate ticket snapshots, and provider rejection when not simulated.
- These tests perform reads of in-memory fixtures only. They cannot submit a close or any order; no Telegram, MT5, Windows, or broker call is used.
- Independent QA/Safety review found two low-severity coverage gaps (group/wrong-chat paths and duplicate ticket fixture handling); handler tests and a fail-closed duplicate-ticket check were added. Follow-up review confirmed the findings addressed.
- Windows MT5 demo acceptance, Windows cursor behavior, broker-specific volume grid validation, manual-only mutation approval/origin evidence, and live Telegram delivery remain pending. This Phase 3A result authorizes no demo execution.

## Phase 3B in-memory simulated close verification

- Full suite: `./.venv313/bin/python -m pytest -q` → **69 passed** on macOS CPython 3.13.9.
- Handler tests use synthetic PTB updates and capture `reply_text`/callback answers. `tests/conftest.py` replaces both `BaseRequest.do_request` and PTB 22.1's concrete `HTTPXRequest.do_request` with assertion failures; a test directly verifies the concrete transport guard.
- Coverage includes confirmed partial and full simulated close; verified short fill and no retry; explicit rejection with unchanged-state verification; uncertain outcome before a state change; lost response after a state change; halt and later-ticket reporting; failed post-dispatch read; stale preview; duplicate confirmation; later-added ticket exclusion; exact fixed-scope result; STATUS observing changed volume; unavailable P/L/commission/swap after partial simulation; invalid short-fill fixture; duplicate tickets on confirmation read; and demo-mode exclusion from simulator injection.
- `SimulatedPositionBook` contains only process-local fixture state. `MockPositionProvider` reads the book and remains read-only; no MT5 writes or `MetaTrader5` import are involved. A simulated unknown result remains uncertain even when state inspection observes a reduction.
- Independent QA/Safety review corrections are recorded in `docs/REVIEW_LOG.md`.
- This does not verify broker execution, real origin evidence, Windows cursor behavior, Windows MT5 demo acceptance, or live Telegram delivery. Manual-only live mutation scope remains an owner decision. Phase 3B authorizes no demo execution.

## Phase 3C durable mock recovery verification

- Full suite: `./.venv313/bin/python -m pytest -q` → **78 passed** on macOS CPython 3.13.9.
- Temporary-file tests cover restart from `PREPARED` before dispatch (abandoned, never resumed), interruption after simulator dispatch and before result recording (`DISPATCHING` becomes unresolved and blocks), completed action-ID replay rejection, initial journal write failure before dispatch (zero simulator calls), syntactically and semantically corrupt JSON, inconsistent command-level unresolved state, continued confirmed STATUS while closes are blocked, and persistence of an earlier verified ticket when a later ticket cannot enter `DISPATCHING`.
- Tests carry an in-memory `SimulatedPositionBook` across handler recreation where needed. This simulates a process restart but is not a process crash test on Windows and does not prove Windows atomic replace/fsync durability.
- `TRADE_MANAGER_CLOSE_JOURNAL_PATH` is separate from the Telegram update cursor path. The journal stores command/recovery intent and per-ticket outcomes, not current positions. `DISPATCHING` is not resolved by volume delta alone; this simulator currently cannot provide an independent durable action-correlated receipt after the result-recording crash window, so recovery remains blocked for operator reconciliation.
- No Telegram/MT5 connection, broker reconciliation, Windows demo acceptance, Windows cursor test, or live Telegram delivery occurred. Manual-only real position eligibility remains an owner decision.

## Phase 4B mock breakeven verification

The normative contract remains in [Phase 4A Breakeven Specification](PHASE_4A_BREAKEVEN_SPEC.md); approved mock policies and implementation evidence are in ADR-013. `./.venv313/bin/python -m pytest -q` passed 119 offline tests on CPython 3.13.9. This verifies only synthetic calculator, PTB handler, simulator, and journal behavior. Owner approval is still required before any production quote-age/timestamp policy or broker-backed capability.

Current tests cover the hand-calculated long and short examples; signed entry commission, fees, swap and explicit exit tariffs; zero versus unavailable; currency mismatch rejection; explicit grid origin; long-up/short-down tick selection and post-rounding net; future/missing/stale quotes and exactly-five-second boundary; invalid clock/max-age/freeze fixture policy; no-SL and protective-stop no-op; long and short stop-distance boundaries; freeze fixture boundaries; non-monotonic calculator failure; BE NOW fixed confirmation, SL-only simulation, fresh STATUS visibility, final fixture drift, origin drift and provider failure; both compound commands; BE-ineligible preflight skip; verified short fill; uncertain close with explicit BE-not-attempted reporting; verified close plus rejected or uncertain BE; uncertain BE halting later-ticket closes; unpersisted close result with explicit BE-not-attempted reporting; uncertain-after-change fresh verification; BE journal restart blocking; replay prevention; and MT5-demo-mode injection rejection.

Stop-distance fixture equality is accepted (`distance >= configured minimum`); freeze fixture equality is rejected (`distance <= configured boundary`). These are local deterministic conventions chosen to make equality testable. They are not claimed to match any broker. The fixture tests use fictional `MOCK_GOLD`; credentials, network requests and real MT5 are blocked/not configured. `tests/conftest.py` retains the Telegram network guards.

Fixtures establish arithmetic and state-transition/reporting behavior only. Windows demo validation must separately establish actual broker economics, history completeness, fee allocation, conversion, exit charges, quote timing, tick grid, stop/freeze rules, SL modification/TP preservation, and result verification. Follow the [Phase 4C Windows demo broker-evidence checklist](DEPLOYMENT.md#phase-4c-windows-demo-broker-evidence-checklist-read-only-collection) only after Phase 2 read-only UAT checks pass; no stop mutation is part of that evidence collection. Windows MT5 demo acceptance, Windows cursor verification, broker reconciliation, live Telegram delivery, and real position-origin eligibility remain pending.

## Phase 2 Windows acceptance resume attempt — 2026-11-22 (Python 3.13 target)

| Check | Result | Sanitized evidence |
|---|---|---|
| Intended Windows x64 UAT host available in this session | **Pending / unavailable** | `uname -s` → `Darwin`; `uname -m` → `arm64`. This session is not the intended Windows host. `command -v py` returned exit 1. No Windows terminal, UAT service identity, or private demo configuration was accessed. |
| Windows CPython 3.13 x64 environment and dependency installation | **Pending** | Windows Python and PowerShell launcher are unavailable here. No Windows venv or `MetaTrader5==5.0.6231` package was installed. The earlier PyPI `cp313-win_amd64` wheel listing does not verify installation. |
| Windows offline suite | **Pending** | Not run because this is not Windows and no Windows venv exists. Existing macOS baseline remains CPython 3.13.9, `./.venv313/bin/python -m pytest -q` → 36 passed. |
| Terminal/package compatibility, identity binding, symbol filtering and demo STATUS cases | **Pending** | No isolated demo terminal or private UAT configuration is available in this session. No MT5 connection was attempted; no credentials, account identifiers, or position data were read or recorded. |
| Cross-instance data-path isolation | **Pending** | No UAT terminal path or second terminal instance was available for comparison. |
| Windows cursor behavior | **Pending** | Windows process/service restart and `.state` cursor behavior could not be exercised on this host. The prior host-local synthetic checks are not Windows evidence. |
| Live Telegram delivery | **Pending** | No approved UAT bot/user setup was available to verify; no Telegram connection was attempted. |

Smallest next action: run the documented checklist on the intended Windows x64 UAT host with Python 3.13 x64 and the isolated demo terminal, using the owner's private configuration. Required sanitized evidence includes interpreter/package/terminal versions, identity-match outcomes, exact configured symbol, data-path comparison, and the applicable STATUS/disconnect/recovery/cursor cases. Keep production/live access out of scope.

## Compact STATUS and multi-position mock scenario

- `./.venv313/bin/python -m pytest -q` → **118 passed** on CPython 3.13.9. `tests/conftest.py` blocks Telegram HTTP requests; no external service or MT5 access was used.
- Handler tests verify the compact symbol/count header, separate position blocks, unavailable versus numeric zero, omitted display-only fields, immediate one-read STATUS behavior, exact-symbol filtering, zero reads for unauthorized/group/legacy callback paths, and message splitting.
- The default local mock regression confirms immediate STATUS shows all three fixtures, `/close_half` still requires confirmation and independently plans and verifies 0.05, 0.13, and 0.2 lots for 0.10, 0.25, and 0.40 starting volumes, and a subsequent immediate STATUS reads 0.05, 0.12, and 0.20 lots. Ticket IDs remain in close previews and results. `TRADE_MANAGER_MOCK_SCENARIO=single` retains the original single-position option.
- This is mock-only handler verification. It does not verify live Telegram delivery, Windows cursor behavior, MT5 demo acceptance, or broker execution.
- Broker validation: XAUUSD contract metadata, tick/currency conversion, stop/freeze rules, partial-close step behavior, commission and swap attribution, hedging/netting mode, fill policy, and actual close/SL verification.
- Failure injection: stale ticket, symbol alias, bad metadata, disconnect, timeout after send, server rejection, partial fill, race with manual close/SL change, missing history, and log/storage failures.
- Specific safety cases: crash after send and before outcome log; repeated update after restart; account identity swap; stale/zero tick; volume reduced since preview; SL already more protective; missing SL; unexpected TP mutation; manual netting reduction race (mutations stay disabled); failure to durably write audit intent blocks send; failure to write outcome stops the batch and triggers observation/reconciliation.
- Compound short-fill: broker-reported, fresh-position and deal evidence prove actual fill less than requested; assert actual volume/percentage is reported, existing SL is unchanged, BE and second close are not dispatched under the same approval, and batch stops for follow-up confirmation.
- Compound unexpected overfill or disagreement among result, position and deal evidence is classified uncertain, no BE is sent, and batch writes halt.

## UAT acceptance

Mock Phase 1 acceptance does not use Telegram, MT5, real credentials, or a durable trade journal. Windows UAT later uses synthetic or small demo positions created manually outside the application. Demonstrate operations where enabled, confirmation, cancellation/expiry, unauthorized and group rejection, duplicate callbacks, broker constraints, failure behavior, no prohibited MT5 request and separate UAT data directories. Verify hedging close targeting; if only netting is available, keep all mutations disabled until no-reversal behavior is proven. Capture redacted evidence and reconcile terminal history.

### Offline UAT command wiring evidence (2026-12-11)

The normal application factory is tested with a fake MT5 binding. Coverage includes UAT `/status` with executor absent; UAT `/calc` and `/risk` broker-analysis handlers; confirmed `/tp` batch, `/sl`, BE NOW, CLOSE ALL, CLOSE 1/3, CLOSE 1/2; manual and verified EA origins; ambiguous-origin skip; preview with zero writes; one ticket-scoped dispatch on confirmation; duplicate/stale/wrong-account rejection; preserved SL or TP; action-button authorization; uncertainty halting later batch tickets and blocking subsequent writes. Factory tests reject production opt-out and executor identity mismatch. Production execution is not exercised. Run `./.venv313/bin/python -m pytest -q`; exact final result is recorded in `REVIEW_LOG.md`.

This evidence is offline only. It does not verify Windows package/terminal compatibility, broker origin classification, quote or stop/freeze behavior, correlated history availability, Windows journal durability, actual execution, or live Telegram delivery. `/basket_be`, `/close_30_be`, and `/close_half_be` remain blocked in MT5 mode because cost attribution is unavailable. `/calc` uses broker `order_calc_profit` plus known swap and excludes commission/fees; `/risk` returns Unavailable when account exposure or future margin behavior cannot be established.

## Production release criteria

All tests pass on pinned Windows build; independent specialist review recorded; broker-specific BE and volume behavior verified; environment/account guards demonstrated; recovery and monitoring rehearsed; protected `master` PR and production approval enforced. A green unit test suite alone is not evidence of real execution correctness.

## Mock shared-stop and account-price estimates

Latest offline verification: `./.venv313/bin/python -m pytest -q` → **173 passed** on CPython 3.13.9. Telegram network guards remain active; no Telegram, MT5, or broker connection was made.

Handler coverage verifies the exact `/start` panel rows and `/status` without a keyboard; entry-only BE NOW with different targets for different entries; BUY-only and SELL-only shared Basket BE including reversed ticket order and differing fixture search bounds; mixed-side, unavailable-cost, and mismatched-quote rejection; more-protective stop no-op; basket membership revalidation before every Basket BE or `/sl` stop leg and duplicate confirmation; `/sl` shared target preview, strict per-ticket entry direction (BUY target below entry; SELL target above), equality skips, preserved TP, no-loosening, invalid/stale preview rejection, and membership/state revalidation. Whole-ticket `/tp` handler cases cover BUY/SELL target direction, equality, assignments constrained to valid ticket-target pairs, skipped tickets with entry reasons, uncovered-target rejection, preserved SL, and zero writes before confirmation. `/calc` covers positive/negative targets, already-met targets, duplicate tickets, mixed sides and empty/unavailable responses; `/risk` covers fictional-threshold estimates, already-reached threshold, missing inputs, nonzero other exposure, duplicate tickets, mixed sides and authorization. These tests establish deterministic mock/fake-binding behavior only. They do not verify that the chosen risk threshold represents any broker/account's actual margin-call rules, nor validate broker stop acceptance, cost attribution, or live calculations.

