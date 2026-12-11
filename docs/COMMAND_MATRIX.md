# Command availability matrix

This matrix describes source wiring and offline fake-binding evidence as of the current checkout. It is not Windows demo acceptance or broker proof.

| Command or flow | Local | UAT | Production writes off | Production writes on | Main guard / evidence |
|---|---|---|---|---|---|
| `/start` | Fresh compact SIMULATED positions plus persistent four-row Reply Keyboard when mock actions are configured | Fresh verified broker positions plus persistent four-row Reply Keyboard, including blocked compounds | Fresh verified live positions plus Reply Keyboard; mutation taps say writes are disabled | Fresh verified live positions plus Reply Keyboard after opt-in; compound BE remains blocked | Shares the `/status` read handler. Exact button text opens a fresh preview when enabled; only inline Confirm proceeds. RISK routes to `/risk`. |
| `/status` | Fresh compact SIMULATED positions plus persistent four-row Reply Keyboard when mock actions are configured | Fresh verified broker positions plus persistent four-row Reply Keyboard, including blocked compounds | Fresh verified live positions plus Reply Keyboard; mutation taps say writes are disabled | Fresh verified live positions plus Reply Keyboard after opt-in; compound BE remains blocked | Immediate read only; exact symbol; no executor dependency. Fake-binding handler tests cover populated, empty, unavailable and writes absent. |
| `/settings` | Per-user local settings file | Same settings interface | Same settings interface | Same settings interface | Settings are preferences, not position state. Offline tests. |
| `/risk` | Fixture calculation | Broker account/exposure reads; currently returns Unavailable when future margin behavior cannot be projected | Same broker read; independent of write flag | Same broker read | `MT5BrokerAnalysis` reads account, all positions/orders, symbol and quote. It does not invent a margin model. Handler fake-binding tests; Windows broker validation pending. |
| `/calc <signed_amount>` | Fixture calculation | `order_calc_profit` by same-side exact-symbol position plus known current swap; commission/fees explicitly excluded | Same broker read; independent of write flag | Same broker read | Mixed sides and missing required inputs are rejected. Fake-binding positive/negative target tests; broker estimate validation pending. |
| `/tp <TP1> [TP2 ... TPN]` whole-ticket batch | Confirmed in-memory TP simulation | Confirmed ticket-targeted TP updates | No executor; blocked | Same confirmed TP updates when explicit flag is true | One target all; two normalize first two saved weights; three use saved split; four or more use equal weights. Requires one ticket per target; preserves SL. Fake-binding handler tests; no demo write yet. |
| `/tp` without prices | Usage text | Usage text | Usage text | Usage text | `/tp_single` remains a separate three-target mock-only ladder. |
| `/tp_single` single-ticket ladder | Confirmed plan only; no TP write | Blocked by local-only wizard guard | Blocked | Blocked | Deliberately separate plan-only local path. |
| `/sl <price>` | Confirmed simulator update | Confirmed broker SL update | No executor; unavailable | Same confirmed broker SL update | Exact ticket scope, broker tick/stop/freeze validation, no loosening, unchanged TP, fresh verification. Handler integration fake binding covers preview/no-write then one confirmed request. Demo evidence pending. |
| BE NOW | Confirmed simulator entry-price stop | Confirmed broker SL update to each eligible ticket's entry | No executor; unavailable | Same confirmed broker SL update | Existing SL policy, no loosening, origin and broker stop checks. Fake-binding handler test. Demo evidence pending. |
| CLOSE ALL, CLOSE 1/3, CLOSE 1/2 | Confirmed simulator close | Confirmed broker close for approved eligible tickets | No executor; unavailable | Same confirmed broker close | Fresh identity/volume preflight; ticket-targeted reducing DEAL only; deal correlation and fresh-state verification. Fake-binding handler tests cover dispatch and replay. Demo evidence pending. |
| BASKET BE | Confirmed mock-only cost model | Blocked: broker cost attribution and remaining-volume inputs unvalidated | Blocked | Blocked | Specific fail-closed handler guard. |
| 30% + BE, 50% + BE | Confirmed mock-only compound flow | Blocked: broker cost attribution and remaining-volume inputs unvalidated | Blocked | Blocked | Specific fail-closed handler guard. |
| Confirm/Cancel callbacks | Bound to user/chat/environment/action/preview and expiry | Same; approval is consumed before fresh read/dispatch | No write callback path | Same | Normal application handler tests cover one-time, stale and duplicate behavior; account identity is rechecked by provider/executor. |
| `/close_third_be` legacy alias | Redirects to `/close_30_be` without preview | Same | Same | Same | Legacy redirect only; real compound BE is blocked. |

## Evidence levels

- **Mock simulation:** local in-memory fixture behavior, not a broker result.
- **Offline verified integration:** synthetic Telegram updates through `build_application()` and fake MT5 binding; no external services are used.
- **Windows demo acceptance:** pending. No Windows host or demo terminal was accessed in this implementation task.
- **Live Telegram delivery:** pending and separate from MT5 acceptance.
- **Production writes:** configuration defaults off; do not enable until all action-specific Windows demo evidence, reviews and a later owner release decision pass.

## First manual UAT `/tp` test

Only run after the Phase 2 Windows read-only checklist passes and the owner separately authorizes this demo write test. Use an existing demo position; do not create a fixture trade.

1. On the isolated Windows UAT host, verify the UAT process uses the demo terminal, expected account, exact broker symbol, `retail_hedging` mode, dedicated data path, pinned package, and a separate recovery journal. Keep production settings and process separate.
2. Choose one existing same-side demo ticket whose origin is shown as `manual` or `ea`, whose current TP and SL are known, and whose target is on the broker tick grid and outside stop/freeze constraints. Ensure no unresolved journal entry exists.
3. Start the UAT bot and send `/status` in the authorized private chat. Compare the fresh exact-symbol ticket list with MT5.
4. With one eligible ticket, send `/tp <TP1>` with a price valid for its side and fresh quote. Review the UAT preview: configured symbol, exact ticket, origin, volume, current → proposed TP, requested 100% weight, and unchanged SL. Confirm that previewing caused no broker write.
5. Tap **Confirm** once. The result must identify each ticket as verified, rejected, or uncertain. If uncertain, do not retry; stop further actions and reconcile using the journal and broker state.
6. In MT5, verify the same ticket's TP changed to the approved target while SL, volume, side, and ticket identity remain unchanged. Send `/status` and compare again. Record sanitized evidence without account IDs, tokens, or raw position details.
7. Do not repeat the test or test other write commands until this action is reviewed and its demo result is recorded. Production writes remain disabled.
