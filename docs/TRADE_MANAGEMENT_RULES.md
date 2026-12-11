# Trade Management Rules

## Current environment execution status

Local close/SL/BE commands use the simulator. Local `/tp` batch confirmation applies TP values to in-memory fixture positions and the local recovery journal; `/tp_single` remains plan-only. UAT wires confirmed `/tp` batch, `/sl`, BE NOW, CLOSE ALL, CLOSE 1/3, and CLOSE 1/2 to the narrow ticket-scoped MT5 executor. These paths have offline fake-binding command integration tests only; Windows demo acceptance and per-command broker evidence are pending. Basket BE and cost-adjusted compound BE remain blocked in MT5 mode because remaining-volume commission/fee/swap attribution and broker calculation policy are unavailable. Production executor creation requires explicit opt-in, remains disabled by default, and was not exercised. See ADR-016 and ADR-017.

The executor only accepts `retail_hedging` accounts. UAT/production netting and exchange modes are blocked. Production config `TRADE_MANAGER_PROD_WRITES_ENABLED` defaults false; production handler availability also checks the opt-in and the application factory rejects executor identity mismatches. Broker quote age, filling mode, stop/freeze behavior, history correlation, Windows journal durability and every operation's demo result require UAT evidence before promotion.

These rules govern the seven operations. STATUS requires authorization and an immediate fresh read but no confirmation; every close or breakeven mutation requires explicit confirmation. Every position read/action uses fresh MT5 data and the exact configured broker symbol; suffix/prefix aliases are not silently accepted. For the mock STATUS slice, use a fictional symbol fixture such as `MOCK_GOLD`; never substitute it for the Windows broker symbol.

## Common preconditions and controls

- Private chat and allowlisted numeric user; configured environment/account identity verified; MT5 connected and trading permitted.
- STATUS is available only to the allowlisted user in a private chat. After authorization, perform one fresh read and reply immediately in that chat. Stale legacy STATUS callback buttons are rejected without reading positions.
- Mutating preview is tied to an opaque one-time token, user, authorized private chat, environment, account, action, expiry, and immutable set of previewed position tickets/identifiers, symbol, side, volume, SL/TP and intended volume.
- Any identity/environment/account change, changed/missing ticket or stable identifier, symbol, side, volume, SL/TP, relevant symbol constraints, or eligibility change invalidates the affected preview ticket. Positions opened after preview are not included and require a new preview/confirmation. If any change affects batch identity or makes scope ambiguous, abort remaining batch writes and request a new preview.
- Before each ticket action, reread account, symbol metadata, and position; validate ticket still exists, exact symbol and direction match preview, volume is finite and valid, quote fresh, and account identity unchanged.
- Unknown execution outcome triggers observation and reconciliation only; never blindly retry. Clearly failed tickets may be skipped while independent tickets continue. Log and report each ticket.
- Partial close request is rounded to nearest broker-valid volume, with actual percent disclosed. If the rounded close or remaining volume violates constraints, reject that ticket.
- Before any mutation, persist an audit intent durably; if persistence fails, do not submit. The unavoidable race between final read and broker processing must be addressed per account mode. Until netting close semantics are proven not to reverse exposure under a concurrent manual change, mutations on netting accounts are disabled. The initial safe policy is exclusive account activity during the short execution window; any observed state change invalidates that ticket.

## Read versus mutation eligibility

- STATUS includes all current positions matching the environment's exact configured symbol, whether opened manually or by an EA. It does not filter by `POSITION_REASON`.
- Owner-approved UAT write eligibility includes manual and EA positions only when `POSITION_REASON` maps reliably to CLIENT/MOBILE/WEB or EXPERT. Missing or unsupported origin is excluded with a per-ticket preview reason. Broker-specific mapping evidence remains a UAT release gate. Local mock trade simulations retain their manual-only fixture policy.
- Proposed POC mutation policy is manual-origin positions only; this is awaiting owner approval and is not authorized by this document alone. Any later mutation requires reliable broker/API evidence that the position is manual-origin. EA-origin or ambiguous-origin positions are excluded and reported; do not infer origin from comments or magic values without validated broker semantics.
- The exact broker symbol and account mode are Windows integration prerequisites. Use one exact symbol per environment. Netting mutations are disabled. Hedging mutations remain disabled until isolated demo evidence validates ticket-targeted close and SL behavior.

## Breakeven definitions

Standalone `BE NOW` targets each ticket's exact entry price without cost adjustment. It still uses fresh quote/tick/stop/freeze validation, requires an existing SL, preserves TP, and leaves an equally or more-protective SL unchanged. It does not claim entry is cost-neutral.

`BASKET BE`, `/close_30_be`, and `/close_half_be` retain the approved Phase 4B mock definition: target the remaining open position only; exclude realized P/L from earlier partial closes. Each fixture supplies one authoritative signed account-currency snapshot of entry commission, fees and swap already attributed to the remaining volume, plus explicit fictional per-lot exit commission/fee tariffs. Post-close fixtures must supply explicit remaining costs; no allocation is performed by the calculator. `KNOWN_ZERO`, `KNOWN_NONZERO`, and `UNAVAILABLE` are distinct; missing required costs block BE and different currencies are rejected. This is approved for mock fixtures only; broker allocation and conversion remain unvalidated. See [Phase 4A Breakeven Specification](PHASE_4A_BREAKEVEN_SPEC.md) and ADR-013.

Mock BE requires an existing SL, preserves more-protective stops as no-ops, never loosens, and changes only SL while preserving TP. A fictional quote must have a timestamp no more than five seconds old under the injected test clock; missing, future, or stale quotes block mock BE. Fixture stop checks use Bid for long and Ask for short, with point distances and tick grid separated. Fixture equality conventions do not predict broker acceptance. UAT BE NOW is wired to set each eligible ticket's SL to its entry after fresh broker validation. Cost-adjusted BASKET BE and compound BE remain disabled in MT5 mode pending Phase 4C broker cost validation. The MT5 read provider remains read-only and separate from the executor.

## Operations

| Operation | Selection and volume | Sequence | Success verification |
|---|---|---|---|
| `STATUS` | All open exact-symbol positions, manual and EA-opened | Read fresh positions immediately after private-user authorization; return positions, an explicit empty result, or unavailable | Read-only; no buttons or confirmation |
| `BE NOW` | Every eligible exact-symbol position; no volume change | Use the exact entry price per ticket without costs; apply existing quote/tick/stop/freeze checks; change only a more-protective SL | Fresh ticket has expected SL or already protective SL; volume and TP unchanged |
| `BASKET BE` (`/basket_be`) | Whole exact-symbol basket | Read all positions first. Reject a BUY+SELL basket. For one side, solve one shared target where combined estimated open P/L plus documented mock costs is nonnegative. Missing costs or any required stop preflight failure rejects the whole preview. Confirm once and revalidate basket membership, position data, costs, quote and stop constraints before dispatch. | Per-ticket SL-only simulation with fresh verification; tighter stops remain unchanged. Persist stop intent and never retry uncertain outcomes. |
| `30% + BE` (`/close_30_be`) | Each eligible position; raw requested close is exactly `position volume × 0.30` before nearest-step rounding | Per-ticket preflight both legs. If BE is ineligible at preview or preflight, skip close for that ticket. Treat broker-valid planned/rounded close volume as intended fill. After that exact fill is verified, re-read remainder and recalculate BE from fresh costs/quote/specs. A verified fill smaller than planned leaves existing SL unchanged and requires fresh confirmation; do not apply BE or send another close under the original approval. | Verify and report close leg and BE leg separately, including requested %, planned % after rounding, and verified actual %. If BE is rejected or cannot be verified after a verified intended close, preserve SL, report close succeeded and BE rejected/failed, no rollback. Uncertain close halts further writes in batch and invokes reconciliation. |
| `50% + BE` | Each position for which both close and BE are eligible | Same sequence as 30% using 50% | Same separate verification and short-fill policy |
| `CLOSE 1/3` | Each eligible position separately | Calculate nearest valid one-third volume; reject unsafe remainder; close once | Verify actual reduced volume/deal; report actual percentage |
| `CLOSE 1/2` | Each eligible position separately | Calculate nearest valid half volume; reject unsafe remainder; close once | Verify actual reduced volume/deal; report actual percentage |
| `CLOSE ALL` | All exact-symbol positions | Close each ticket at its fresh full volume, individually | Verify each ticket closed; residual/unknown reported, no retry |

`/sl <price>` previews one shared exact price for the basket, shows each ticket's current → proposed SL or skip reason, and confirms once. Validate quote, tick grid, stop distance and freeze rules. Skip a ticket if the requested price would loosen its current SL. Revalidate the whole basket and relevant state before simulated SL-only updates; preserve TP.

`/start` and `/status` immediately summarize all fresh exact-symbol positions as a basket: inferred side or `Mixed BUY/SELL`, exact symbol, count, total lots, signed floating P/L, shared/mixed SL, current active TP levels and basket breakeven. TP levels come from applied position state, never a preview or saved assignment. If tier mapping is unclear, show Mixed; more than three active levels show their count. Local basket BE uses the existing mock costs and quote calculator. Broker-backed cost-adjusted basket BE is unavailable while remaining-volume commission/fee inputs are not established. Distance is shown in price units because no verified XAUUSD pip convention exists; do not infer a pip from point or tick size. BUY uses Bid and SELL uses Ask for closing-price distances.

`/calc <signed_amount>` reports current basket P/L, requested total basket P/L in account currency, estimated price, and directional distance from the correct close-side quote. It reuses the existing mock/broker profit calculator and its documented cost inputs. Only exact equality is already at target; a target below current P/L, including a more-negative target, must still be solved. Missing inputs, mixed sides, or no valid price produce an unavailable reason; no positions change.

`/risk` is an account summary with fresh floating P/L, equity, used/free margin, margin level, stop-loss coverage, stop-out threshold and a separately labeled margin-call estimate when supported. A stop-fill P/L estimate covers only positions with SLs, is calculated at their stated SL prices, and is not a fill guarantee. Missing required costs make it unavailable. The local mock account has a fictional margin-call threshold of 50% equity/used margin, fixed used margin and zero other exposure; no mock stop-out threshold is configured, so its stop-out projection is unavailable. Broker `margin_so_call` and `margin_so_so` are distinct; never substitute one for the other. Broker price projection is unavailable when other exposure or future margin behavior cannot be modeled. Mixed-side baskets remain visible in STATUS and `/risk`, while one-sided price projections are unavailable. These are immediate read-only outputs.

“Eligible” excludes missing, changed, invalid, non-tradable, or constraint-violating positions; the report states each exclusion. Read-only status may report all exact-symbol positions even if not eligible for mutation.

## Broker volume constraints

Use `SYMBOL_VOLUME_MIN`, `SYMBOL_VOLUME_MAX`, and `SYMBOL_VOLUME_STEP`. The close deal itself must satisfy deal min/max/step. For partial operations the residual must remain a valid position at least minimum volume, unless exact full closure is intended. Max volume may require broker handling; never split a requested close into repeated transactions without a later explicit design. Rounding is nearest, not a promise that requested percentage can be exact.

## Phase 3A mock-only preview behavior

The implemented `/close_third`, `/close_half`, and `/close_all` handlers are simulation-only. They read exact-symbol positions from the mock provider, plan each ticket independently using fictional volume rules (`min=0.01`, `max=100.00`, `step=0.01`, grid origin `0`), and display requested/planned volume and percentages or a per-ticket skip reason. Partial rounding uses Decimal half-up ties. A partial plan is skipped if the rounded close is invalid, equals the full position, or leaves an invalid/below-minimum remainder. CLOSE ALL plans exactly the current volume and does not use percentage rounding. `/close_30_be` independently requests exactly 30% before the same rounding/validation; `/close_half_be` requests 50%. The legacy `/close_third_be` command only directs users to `/close_30_be`, with no preview or provider read. Standalone `/close_third` remains one-third.

The later UAT decision approves manual and EA positions only when origin is reliably identified; local simulated candidates remain manual-only. Unknown-origin positions are skipped and named in the preview. A one-time confirmation is bound to user, private chat, environment, account, action and immutable preview manifest. On confirmation, approval is consumed before a fresh read; each previewed ticket is checked for identity, symbol, direction, volume, SL/TP and origin. Positions added after preview are excluded. A changed/missing scoped ticket invalidates the preview. UAT action wiring is offline-verified only and requires Windows demo acceptance before any separately authorized real write.

## Phase 3B in-memory simulated execution

Only an explicitly selected `mock` runtime may receive `MockCloseSimulator`; runtime `mt5-demo` never receives the simulator, and simulator injection is rejected unless both provider and configuration identify mock mode. `SimulatedPositionBook` owns transient fixture state. `MockPositionProvider` remains read-only and reads snapshots from that book; the simulator is a separate component and has no MT5 import, order API, or connection.

After confirmation consumption and fresh manifest validation, apply each approved planned quantity to only that previewed manual-origin fixture ticket. Read through the provider after every simulated outcome and compare before/after volume. A full fill is verified only when the expected reduction is observed. A valid short fill reports requested, planned, verified actual volume, actual percentage and remainder; never automatically retry it. A deterministic rejection is reported only after a fresh read verifies no volume change; the batch may continue. Any uncertain outcome, read failure or mismatch halts further simulated closes, reports the current ticket as uncertain and every later ticket as not processed; never retry. A lost response after a fixture state change remains labeled uncertain even when the read shows a reduction. Subsequent STATUS reads show the in-memory volume. Because the simulator does not recalculate financial lifecycle state, floating P/L, commission and swap become unavailable on a partially reduced fixture rather than retaining stale values. This simulated policy does not authorize real manual-position mutations.

## Failure handling

- Preconditions fail: no mutation; refresh preview or report reason.
- Broker returns rejection: record rejection and continue other tickets.
- Result unknown: observe/reconcile, label unknown, stop further actions for that ticket, no retry.
- Verified close, failed BE: do not attempt rollback/reopen; report close succeeded and BE failed.
- Verified BE, failed close in combined operation: report BE not run or its actual outcome; actions are independently checked.
- Any identity mismatch/disconnection: stop the whole operation immediately.
- Manual change between preview and send invalidates the affected ticket. Netting accounts remain mutation-disabled pending broker-tested no-reversal semantics; no safe assumption is made that the ticket parameter alone prevents a race from reversing exposure.

## Confirmation replay and recovery

- A mutation confirmation is consumed atomically on the first valid `Confirm` callback, before attempting the operation. `Cancel`, expiry, authorization mismatch, or process restart invalidates it. STATUS has no confirmation; if MT5 is unavailable, report unavailable and a later `/status` command performs another fresh read.
- Persist Telegram update/callback IDs or an equivalent monotonic acknowledged-update cursor. A replayed command/callback is rejected across restarts; a genuinely new command can create a new confirmation. Old confirmation tokens are process-epoch bound and always rejected after restart. This small command-transport cursor is separate from the mutation recovery journal.
- An unreadable or inconsistent mutation journal blocks all further mutations; status reads may continue if the MT5 connection itself is healthy.
- The future mutation journal stores command/recovery state only, never current positions. Before dispatch, durably record a unique action ID, consumed confirmation, identity/environment, fixed position manifest, intended request, and state `PREPARED`; durably transition to `DISPATCHING` immediately before adapter dispatch. A write failure blocks dispatch.
- Crash in `PREPARED` proves no dispatch was entered under this ordering; mark abandoned after restart and require new confirmation. Crash in `DISPATCHING`, including after server execution but before a response/result record, is ambiguous: do observation-only reconciliation using fresh MT5 position state and related deal history; never resend. Record `VERIFIED`, `NOT_APPLIED`, `PARTIAL`, or `UNRESOLVED` with evidence. If evidence is delayed/conflicting or journal cannot be read, halt mutation writes pending operator reconciliation. No durable journal is required for mock STATUS.

### Phase 3C simulator recovery behavior

The mock close simulator uses `.state/mock-close-recovery.json` (configurable with `TRADE_MANAGER_CLOSE_JOURNAL_PATH`). This file is command/recovery state only; the simulator's fixture book remains the position-state source, and Telegram's update cursor remains a separate file. The journal is atomically replaced after writing and flushing a same-directory temporary file. This implementation has only been exercised on macOS; Windows service ACL, filesystem flush, and atomic-replace behavior require Windows verification.

Before simulator handoff, persist the consumed-approval digest, environment/action/user/chat, fixed ticket intent, and command `PREPARED`; persist each ticket's `DISPATCHING` state immediately before its one simulator call. A pre-dispatch write failure means no simulator call is made. On restart, a command with only `PREPARED` tickets is abandoned and never resumed. A ticket left in `DISPATCHING` becomes unresolved; later tickets are marked not processed and all new simulated closes are blocked. A previously persisted ticket outcome remains reportable even if a later ticket is not dispatched.

An unresolved dispatch can only be cleared when an authorized operator has action-correlated evidence identifying that exact approved action/ticket and evidence matching the intended quantity and authoritative post-state. The current mock simulator has no separately durable receipt, and Phase 3C provides no automatic or manual journal-clearing interface; therefore a crash after dispatch but before the outcome record remains blocked. A volume change alone cannot identify which command caused it and is not sufficient. Do not edit/delete the journal as a recovery shortcut. STATUS remains available because it reads the position provider and does not depend on the journal. Mock process-restart tests on macOS are not evidence of Windows durability or broker reconciliation.

## Compound command Telegram result examples

Illustrative wording; no real broker result is implied.

1. **Both legs verified:** `Ticket 123: close verified — 0.30 lots (30.0%) closed; 0.70 lots remain. BE verified — SL set to 2,345.60. TP unchanged.`
2. **Close verified, BE rejected:** `Ticket 123: close verified — 0.30 lots (30.0%) closed; 0.70 lots remain. BE rejected — required exit commission is unavailable. Existing SL unchanged. No retry sent.`
3. **Verified short fill:** `Ticket 123: partial close verified — 0.20 lots (20.0%) closed of the requested 0.30 (30.0%); 0.80 lots remain. Existing SL unchanged; BE not applied. Request a new preview and confirmation for any follow-up.`
4. **Uncertain close:** `Ticket 123: close outcome uncertain — MT5 state and deal evidence do not agree yet. BE was not attempted. Remaining batch writes halted. Do not retry; reconcile MT5 state before requesting another action.`

A fill larger than requested, or any disagreement between broker result, fresh position and deal evidence, is unexpected/uncertain: do not apply BE, halt the batch and reconcile before another write.

