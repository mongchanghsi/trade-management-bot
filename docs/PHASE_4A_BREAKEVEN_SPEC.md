# Phase 4A — Cost-adjusted breakeven contract and mock acceptance

**Status:** specification completed in Phase 4A. Its mock-only policies were approved for Phase 4B and implemented for synthetic fixtures under ADR-013. It still does not authorize broker-backed BE, MT5 cost reads, or MT5 writes; those remain gated by Phase 4C owner approval and Windows demo evidence.

**Mock-scope supersession:** This historical specification originally included standalone BE NOW in the cost-adjusted contract. The later owner instruction and ADR-015 supersede that one command for mock behavior: BE NOW targets exact entry without costs. The cost-adjusted rules here continue to govern compound BE and Basket BE mock calculations. This does not resolve broker-backed policy.

## 1. Scope and proposed contract

This contract's historical scope was `BE NOW`, `30% + BE`, and `50% + BE`, separately for each exact-symbol position. Under the mock-scope supersession above, its cost-adjusted per-ticket rules apply to `30% + BE` and `50% + BE`; standalone BE NOW is entry-only. The proposed POC target is **breakeven for the position volume that remains open after the approved close**. Realized P/L from earlier partial closes is outside this target. A displayed target is an estimate under an explicit, validated cost model; it is not a guaranteed eventual fill price or a guarantee against slippage, gaps, fees changed by the broker, or conversion-rate changes.

For a candidate stop price `p` and remaining volume `V`, define all costs as signed account-currency cash flows: expenses are negative, credits are positive. Then:

```text
estimated_net_at_stop(p) =
    order_calc_profit(side, symbol, V, entry_price, p)
  + allocated_entry_commission_remaining
  + allocated_other_fees_remaining
  + accrued_swap_remaining
  + estimated_exit_commission(V)
  + estimated_exit_fees(V)
```

Map `side=BUY` to MetaTrader `ORDER_TYPE_BUY` and `side=SELL` to `ORDER_TYPE_SELL` when calling the profit calculator. The proposed grid is `price_grid_origin + k * tick_size`. MetaQuotes exposes tick size but does not expose a distinct grid-origin symbol property; `price_grid_origin` is therefore a broker-validated grid convention, not a directly supplied API field. A fixture explicitly supplies it; zero is not silently assumed for a broker. The first candidate price tick at or beyond entry in the favorable direction is `origin + ceil((entry-origin)/tick_size) * tick_size` for a long and `origin + floor((entry-origin)/tick_size) * tick_size` for a short. The solver objective is the first candidate tick at or farther in that favorable direction where `estimated_net_at_stop(p) >= 0` (minimum favorable movement reaching the estimated threshold). If net at that initial candidate tick is already nonnegative, use that tick; constraints may still make the stop unusable. Search only within an explicit finite maximum favorable-price range/tick count configured for the fixture or environment. If there is no solution in that bound, return unavailable. If evaluated results are non-monotonic in the search range beyond declared numeric tolerance, or a unique first threshold cannot be established, return unavailable rather than selecting an arbitrary root. This handles positive credits without moving a long target below entry or a short target above entry. `order_calc_profit` estimates price-based profit in the current account/environment; it does not make the fee terms known.

### Cost input states and treatment

Every required cost component must be represented as exactly one of:

- `KNOWN_ZERO`: evidence says the amount is zero for this component and scope. Missing data is never encoded as zero.
- `KNOWN_NONZERO(amount, currency)`: signed value, source, scope, and conversion into account currency are recorded.
- `UNAVAILABLE(reason)`: missing, incomplete, stale, unclassified, ambiguous, or not reliably attributable. Any required `UNAVAILABLE` makes BE unavailable.

| Component | Proposed treatment for remaining-position target | Approval/evidence gate |
|---|---|---|
| Entry commission | Include the portion attributable to the remaining volume. A pro-rata allocation by remaining volume is only a candidate policy; it is not presumed correct after broker partial-close accounting. | Owner must approve the allocation convention; demo history must confirm actual charging/sign and residual attribution. |
| Estimated exit commission | Include the estimated charge for closing the entire remaining volume at the hypothetical stop, using an explicit broker tariff/model. Do not infer it from past entry commission unless validated. | Owner approval of the read/calculation surface and broker evidence for rate, minimum, tiering, side, and partial/full-close schedule. |
| Other fees | Classify entry, holding, and exit fees separately and allocate only the portion attached to the remainder. Unclassified balance/commission/fee deals block BE. | Owner approves deal-history reads; broker evidence establishes fee types, sign, currency, timing, and allocation. |
| Accrued swap | Include the signed accrued amount attributable to the still-open remainder once. Do not add both `POSITION_SWAP` and history-deal swap values unless broker evidence proves they are non-overlapping. | Broker evidence must show what position swap represents after partial closes and which source is authoritative. |
| Account currency and conversion | Convert each non-account-currency cost using a declared, timestamped, side-correct conversion source and rounding rule. `order_calc_profit` supplies its own current-environment account-currency estimate for its price-based P/L only. | Owner approval and broker/demo evidence for conversion source, rate side, timestamp/freshness and rounding. Unsupported currency conversion blocks BE. |
| Previously realized P/L/costs | Exclude realized price P/L and costs attributed to already closed volume from the proposed residual-position target. Do not include the P/L of prior partial closes to make the remainder appear at breakeven. | This is the proposed POC definition; owner confirmation required. Cost allocation still must prevent double counting. |

If an opening fee, commission, swap, or exit charge cannot be separated reliably between closed and remaining volume, mark the required input unavailable. No fallback such as zero, volume-only prorating, or a universal XAUUSD contract formula is allowed without owner approval and broker evidence.

## 2. Price, quote, and stop validation

The solver consumes fresh position, account-currency, symbol-specification, cost, and quote snapshots. Quote age must be measured from the quote timestamp against an explicit configured maximum age. That age threshold and whether the timestamp clock is comparable to the host clock are owner/broker configuration decisions; missing timestamp, non-finite/non-positive bid or ask, crossed quote, incomparable/stale timestamp, or stale quote makes BE ineligible. For a buy position the protective SL is checked against Bid; for a sell position it is checked against Ask. A displayed preview must state quote timestamp/age, account currency, cost model status, estimated BE price, and that actual fill may differ.

Use `SYMBOL_TRADE_TICK_SIZE` for the price grid and `SYMBOL_POINT` for stop/freeze levels expressed in points; digits alone do not define a tradable tick grid. For a raw solution between ticks:

- **Long:** round upward to the next tick (toward the more protective/higher stop), then recalculate `estimated_net_at_stop` at that rounded tick and require it remains nonnegative.
- **Short:** round downward to the next tick (toward the more protective/lower stop), then recalculate net at that rounded tick and require it remains nonnegative.

Long and short stops must also satisfy the configured broker's side-specific distance from current Bid/Ask and `SYMBOL_TRADE_STOPS_LEVEL * SYMBOL_POINT`. `SYMBOL_TRADE_FREEZE_LEVEL` and broker-specific modification behavior are an independent gate: if the broker-validated freeze predicate for modifying the current SL is true, do not attempt a change; report BE unavailable. The predicate can depend on the current SL and/or candidate SL distance from the relevant close quote and broker-specific boundary semantics; do not infer a universal equality rule. Fixtures must declare which price(s) the broker's predicate uses and test just inside, at, and outside the boundary for each applicable price. Stops/freeze metadata may change between preview and action, so re-read and revalidate immediately before any future write. Passing a local distance calculation is not proof the broker will accept a stop.

Monotonicity rules: a long SL may only stay equal or increase; a short SL may only stay equal or decrease. If a fresh read confirms the position is still open and its active SL is already equally or more protective than the estimated target, report `BE already protected; no change` and do not send a modification. This no-op is not evidence that the stop has executed or guarantees its eventual fill. If the existing SL is less protective, the candidate must pass every price, cost, quote, stop, freeze, identity, and precision check. **No existing SL:** under the current proposed policy, BE is ineligible and no new SL is added until the owner explicitly approves first-stop behavior and its broker-specific validation. No path may clear or loosen SL; TP is always preserved.

The estimated stop is not an execution-price promise. On a later stop trigger, the fill may differ due to gaps, slippage, spread, execution policy, price movement, changed conversion, and charges. User output must say “estimated BE stop” and “estimated net at stop”; after a future modification, success must be reported only after fresh MT5 data verifies the SL, ticket/volume, and unchanged TP. It must not claim realized breakeven or guaranteed zero-loss execution.

### Hand-checkable fictional examples

These examples are arithmetic fixtures only. They assume `order_calc_profit` is linear at `$100 per $1.00 price move per 1.00 lot`, account currency USD, no conversion, zero spread effect inside the profit function, tick size `$0.10`, fixture grid origin `0.00`, and all signed costs are already correctly attributed to the remaining volume. They do **not** describe any broker's XAUUSD contract.

1. **Long, known costs:** volume `0.20`, entry `2300.00`; attributed entry commission `-$4.00`, other fee `-$1.00`, accrued swap `+$0.50`, estimated exit commission `-$4.00`, exit fee `-$0.00` (known zero). Cost sum `-$8.50`. At `$100/lot/$1`, `0.20` lot earns `$20.00` per `$1.00`; raw solution is `2300.00 + 8.50/20 = 2300.425`. Round upward to tick `2300.50`. At rounded target, gross estimate is `+$10.00`, net estimate `+$1.50`; at prior tick `2300.40`, gross is `+$8.00`, net is `-$0.50`. A long stop must still be below Bid by the broker's required distance; if current Bid/constraints do not allow `2300.50`, result is BE-ineligible rather than a looser substitute.
2. **Short, known costs:** volume `0.10`, entry `2300.00`; allocated costs total `-$2.30`. The position earns `$10.00` per `$1.00` downward move, so raw solution is `2300.00 - 2.30/10 = 2299.77`. Round downward to `2299.70`. Gross estimate is `+$3.00`, net estimate `+$0.70`; at prior tick `2299.80`, net would be `-$0.30`. A short stop must still be above Ask by the broker's required distance; otherwise the result is BE-ineligible.
3. **Known zero versus missing:** if every required fee/commission/swap component is independently evidenced `KNOWN_ZERO`, the raw target in this fixture is entry `2300.00`. If, for example, exit commission is absent from the tariff or entry commission allocation is unknown, the result is `UNAVAILABLE`; it is not the same as the zero-cost target.

## 3. Operation and compound-state contract

All command previews require explicit one-time confirmation. The preview is informational, shows no write has occurred, labels costs and target as estimates, and binds to environment/account/action and a fixed set of position identities plus relevant fields. Any change to account identity, position identifier/ticket, symbol, side, volume, entry, SL, TP, quote freshness, costs, symbol specs, tick grid, or stop/freeze levels invalidates that ticket and requires a fresh preview/confirmation.

- **BE NOW:** after confirmation, read fresh state and independently evaluate every eligible position. An ineligible ticket is skipped with the missing/invalid input reason. For eligible tickets, future implementation may modify SL only; it never modifies TP or position volume. Verify each result from fresh MT5 state.
- **30% + BE / 50% + BE:** preview/preflight both the close and BE legs for each ticket. If BE is ineligible at preview or final preflight, skip the close for that ticket. Define the intended fill as the broker-valid **planned/rounded close volume**, not the raw percentage calculation. A verified fill equal to the planned amount permits a fresh remainder read and a new BE solve from the actual remainder and current costs/quote/specs. Revalidate before applying SL.
- **Verified short fill:** if fresh position/deal evidence verifies a fill smaller than the planned amount, report requested percentage, planned amount, actual closed volume and percentage, and actual remaining volume. Leave the existing SL exactly in place; do not apply BE, send another close, or retry under the consumed approval. Require a new preview and confirmation for any follow-up. This remains the Phase 3B/3C rule.
- **Close verified, BE fails:** report `close verified` and `BE rejected/unavailable/unverified` as separate legs, show actual close and remainder, and never repeat the close under that approval. For a definite broker rejection, report that the existing SL remains only if a fresh read verifies it. If an SL request outcome is uncertain, do not claim the SL remained unchanged: perform read-only reconciliation; if still uncertain, label BE uncertain, halt remaining writes, do not retry SL, and require reconciliation. TP must remain unchanged; if fresh state shows an unexpected TP change, halt and report the discrepancy. No rollback by opening a position is permitted.
- **Uncertain close:** if dispatch evidence is delayed, inconsistent, missing, or uncertain, do not attempt BE, halt all remaining writes in the batch, label the close uncertain, and require reconciliation before retry. The Phase 3C journal remains unresolved and blocks further simulated closes; a changed volume by itself cannot resolve it. For any later real write implementation, use action-correlated broker evidence and follow the recovery contract before another write.

Example result wording:

```text
SIMULATION — no real trade was placed.
Ticket 41: close verified — planned 0.30; verified 0.30 closed (30.0%); 0.70 remains.
Ticket 41: BE verified — estimated stop 2,300.50; estimated net at stop +$1.50 USD. TP unchanged.
```

```text
Ticket 41: close verified — planned 0.30; verified 0.20 closed (20.0%); 0.80 remains.
Ticket 41: BE not attempted — verified short fill; existing SL unchanged. Request a new preview and confirmation for any follow-up.
```

```text
Ticket 41: close uncertain — action-correlated fill evidence unavailable. BE not attempted; remaining batch writes halted. Do not retry; reconcile before a new request.
```

## 4. Future mock fixture contract and acceptance matrix

The future mock-only implementation must inject a deterministic `ProfitCalculator` and immutable fixture snapshots; it must not import or connect to MetaTrader5. A fixture contains: fictional exact symbol; position ticket and stable position ID; BUY/SELL; original/current volume and entry; current SL and immutable TP; account currency; bid, ask, quote timestamp and age; point, tick size, validated fixture price-grid origin, digits, stop level and freeze level; cost components with status, signed amount, currency, provenance and allocation scope; and a profit-calculator response for action/symbol/volume/open/close returning account currency or an explicit unavailable/error. The fixture must state its synthetic P/L function and assumptions. No unspecified numeric cost defaults are allowed.

| Acceptance case | Fixture / expected result | What it proves |
|---|---|---|
| Long known nonzero costs | Example 1; `2300.50` estimated tick, net `+$1.50`; lower tick net negative | Sign convention, solver, upward tick rounding |
| Short known nonzero costs | Example 2; `2299.70`, net `+$0.70`; higher tick net negative | Side-specific solver and downward tick rounding |
| Entry not on price tick grid | Explicit nonzero grid origin/tick; entry lies between ticks | Long initial candidate is `origin + ceil((entry-origin)/tick)*tick`, short is `origin + floor((entry-origin)/tick)*tick`; never infer origin from digits |
| All required costs known zero | Entry-price target if valid by quote/stop constraints | Zero is accepted only with explicit evidence |
| Required commission/fee/swap unavailable | Any required component `UNAVAILABLE` | BE unavailable, no mutation request |
| Entry commission and other fee | Signed known amount with explicit remaining allocation | Cost components included once; ambiguous allocation blocks |
| Exit commission/fee | Known tariff, known zero tariff, and missing tariff fixtures | Estimate is separate from history; missing is not zero |
| Swap | Positive/negative accrued amount and unavailable case | Signed treatment, no double counting; unavailable blocks |
| Non-account-currency cost | Supported timestamped conversion fixture and missing/stale conversion | Conversion and freshness policy; unsupported conversion blocks |
| Existing stop equally/more protective | Long `SL >= target`; short `SL <= target` | No-op without weakening the stop |
| Existing stop less protective | Valid target beyond current protective level | Candidate permitted only if all constraints pass |
| No existing SL | `SL=None` | Ineligible under current proposal; no first stop added |
| Invalid side placement / stops distance | Long target not below Bid by configured distance or short not above Ask | Reject BE, no substitute price |
| Stop-distance boundary | Fixture tests candidate just inside, exactly at, and just outside configured stop-level distance from the correct Bid/Ask | Enforce explicitly configured boundary behavior; no write when invalid |
| Freeze constraint | Fixture declares broker-specific predicate and tests just inside, exactly at, and just outside its boundary against current/candidate SL and close quote as applicable | Reject/skip when predicate says frozen; no write attempt |
| Missing, crossed, non-finite or stale quote | Invalid timestamp/age or prices | BE unavailable |
| TP preservation / concurrent state change | TP differs or relevant input changes after preview | Invalidate; never alter TP |
| `30% + BE` and `50% + BE`, full planned fill | Close fixture exactly planned rounded amount, fresh remainder and refreshed costs permit BE | Re-solve from actual remainder, verify legs independently |
| BE ineligible at preflight | Missing cost/quote/SL policy or invalid stop | Skip close for that ticket |
| Verified short fill | Receipt/deal + fresh state prove actual < planned | Report actual; preserve SL; no BE or retry; fresh approval required |
| Close verified, BE rejected/unverified | Close exact planned fill; stop leg rejection or no matching fresh SL | Separate leg reports; do not repeat close |
| Uncertain BE-SL modification | Close exact planned fill, SL request response lost/ambiguous, fresh read cannot establish outcome | Label close verified and BE uncertain; observation-only reconcile, no SL retry, no claim SL unchanged, halt remaining writes until resolved |
| Uncertain close before/after fixture state change | Uncertain receipt or evidence mismatch | No BE, halt batch, journal/recovery block, no retry |
| Duplicate/replayed confirmation | Same confirmation callback twice | At most one simulated close/BE attempt |

Mock fixtures prove only deterministic arithmetic, state transitions, authorization/confirmation behavior, and reporting. They do not prove broker fee attribution, commission tariff, conversion, calculation mode, quote freshness service behavior, stop/freeze acceptance, SL modification semantics, execution price, or durability/reconciliation. Those require isolated Windows demo evidence and, for cost allocation, actual broker/account history inspection. All future automated tests remain offline and must assert the MT5 write binding is unreachable in mock mode.

## 5. MT5 read proposal and verified API facts

The future domain design proposes `history_deals_get(position=POSITION_IDENTIFIER)` to retrieve deals filtered by `DEAL_POSITION_ID`, and `order_calc_profit(action, symbol, volume, price_open, price_close)` to estimate price-based P/L in the current account currency/environment. Official MetaQuotes documentation states the former returns matching deal tuples or `None` on error; it does not guarantee completeness or residual cost allocation. The latter returns an estimated monetary result or `None` on error; it does not include commission, fee allocation, or guarantee an eventual fill. Deal records expose `commission`, `fee`, `swap`, and `position_id` fields. Position properties expose `POSITION_IDENTIFIER`, cumulative `POSITION_SWAP`, `POSITION_PROFIT`, and `POSITION_SL`; the stable identifier is intended to find related deals even if a position ticket changes during its lifecycle. Symbol properties include point, trade tick size, stop and freeze levels. These facts describe the official API; they do not prove the broker supplies complete or economically allocatable data.

These calls are outside the current adapter allowlist. **Owner approval is required** before adding `history_deals_get` and `order_calc_profit` to the read surface. The actual broker's history completeness, commission/fee/swap signs and attribution, remaining-volume allocation, conversion, exit tariff, and stop/freeze behavior remain unverified. No API claim here means demo verification. References:

- MetaQuotes [Python `history_deals_get`](https://www.mql5.com/en/docs/python_metatrader5/mt5historydealsget_py).
- MetaQuotes [Python `order_calc_profit`](https://www.mql5.com/en/docs/python_metatrader5/mt5ordercalcprofit_py).
- MetaQuotes [Python `symbol_info_tick`](https://www.mql5.com/en/docs/python_metatrader5/mt5symbolinfotick_py) for bid/ask and tick-time fields; timestamp age authority remains broker/clock dependent.
- MetaQuotes [Deal properties](https://www.mql5.com/en/docs/constants/tradingconstants/dealproperties).
- MetaQuotes [Position properties](https://www.mql5.com/en/docs/constants/tradingconstants/positionproperties).
- MetaQuotes [Symbol properties](https://www.mql5.com/en/docs/constants/environment_state/marketinfoconstants) and [stop/freeze distance discussion](https://www.mql5.com/en/book/automation/symbols/symbols_spreads_levels).

## 6. Decisions and gates

The following mock-only decisions were approved before Phase 4B; approval does not extend to broker-backed behavior:

1. Remaining-position target; exclude realized P/L from earlier partial closes.
2. One authoritative fixture snapshot supplies signed entry commission, fees and accrued swap already attributable to remaining volume; post-close fixtures supply explicit post-close values without reallocation.
3. Use an explicit fictional exit commission/fee tariff; required missing costs make BE unavailable.
4. Account-currency amounts only; reject other currencies. Conversion policy remains a Phase 4C decision.
5. Require an existing SL, never loosen it, and report an equally/more protective stop as a no-op.
6. Use an injected clock and five-second maximum fixture quote age; reject missing, future and older timestamps. Production age and timestamp authority remain pending.

Broker evidence gates before any real BE is enabled: package/API behavior on the Windows terminal; actual XAUUSD symbol specification and account currency; history completeness and cost signs/attribution after partial closes; exit cost tariff; `order_calc_profit` consistency against demo calculations; tick rounding; quote timestamp/freshness; stop/freeze validation; confirmed SL-only modification preserving TP; and fresh-state verification. Netting remains mutation-disabled; hedging still needs ticket-targeted demo evidence. Mock implementation and passing tests do not authorize demo/live BE.
