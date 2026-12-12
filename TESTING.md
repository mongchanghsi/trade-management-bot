# XAUUSD Telegram Trade Manager — manual testing

Use this checklist with the project revision you intend to run on Windows. Mark each bullet **Pass**, **Fail**, or **Blocked**. A scenario without a suitable fixture is blocked. Record the revision, Python and MT5 versions, mode, and expected versus actual result. Redact tokens, login IDs, private paths, and position details from shared evidence.

Current offline verification for this change is recorded in `docs/REVIEW_LOG.md`. The normal application factory now wires UAT broker reads and confirmed write handlers to the narrow MT5 executor. Handler tests use a fake MT5 binding and do not establish Windows or broker acceptance. No live account, Telegram service, or real write was used. See the [command matrix](docs/COMMAND_MATRIX.md).

## Environment selection and legacy migration

- `TRADE_MANAGER_ENVIRONMENT` is required and case-insensitive: `local`, `uat`, or `prod`. Legacy `local-mock` is an alias normalized to `local`.
- `local` selects the mock provider, requires no MT5 package or MT5 identity settings, and labels STATUS `SIMULATED`.
- `uat` selects the Windows MT5 provider and rejects any account that is not the configured demo account. Broker-backed `/risk` and `/calc` and confirmed `/tp`, `/sl`, BE NOW and close flows are wired; actual Windows demo acceptance remains pending.
- `prod` selects the Windows MT5 provider and rejects any account that is not the configured live account. Read-only `/status`, `/risk`, and `/calc` work independently of the write flag. Writes default off and require the explicit production flag; do not enable it as part of this validation.
- `TRADE_MANAGER_PROVIDER` is optional and deprecated. Remove it from existing `.env` files. If retained temporarily, `mock` agrees only with `local`; `mt5-demo` agrees with `uat` or `prod`. A conflict stops startup and gives a migration error. The provider is derived from the environment.
- For local, copy `.env.example`, set Telegram credentials privately, and use `TRADE_MANAGER_SYMBOL=MOCK_GOLD`. For UAT/prod, use separate private configuration, terminal/data paths, bot token, cursor, logs, and state paths. See `docs/DEPLOYMENT.md` for Windows identity collection.

`MT5_EXPECTED_ACCOUNT_MODE` accepts case-insensitive names only: `retail_hedging`, `retail_netting`, or `exchange`. They are checked against the corresponding MetaTrader5 `ACCOUNT_MARGIN_MODE_*` constant. Tests' fake binding values are 2, 0, and 1 respectively; numeric `.env` values are not accepted. This setting describes margin/netting mode, while UAT demo versus production live is checked separately from `account_info().trade_mode`.

## 1. Set up Windows VPS and MT5 demo

- Connect to the Windows x64 VPS through Remote Desktop. Install CPython 3.13 x64 and your broker's Windows MT5 terminal. Put the project in its own folder on the VPS. Run the first test in the same Windows user session as the terminal.
- Open the dedicated MT5 instance and sign in to the **demo** account there. Record privately the exact symbol (including any suffix), login, server, account mode, terminal build, executable path, and data folder. In MT5 use **File → Open Data Folder** to locate that instance's data folder. Compare paths if another instance is present.
- The Python bot runs beside MT5. Point it to the already installed executable. There is no project EX5 to upload or attach. [MetaQuotes initialize reference](https://www.mql5.com/en/docs/python_metatrader5/mt5initialize_py) · [Terminal information](https://www.mql5.com/en/docs/python_metatrader5/mt5terminalinfo_py)
- In PowerShell at the project root, create the environment and run the offline tests **before** configuring Telegram. Confirm the architecture check reports `64`.

```powershell
py -3.13 -c "import sys, struct; print(sys.version); print(struct.calcsize('P') * 8)"
py -3.13 -m venv .venv-uat
.\.venv-uat\Scripts\python.exe -m pip install -e '.[dev,mt5-demo]'
.\.venv-uat\Scripts\python.exe -m pip show MetaTrader5
.\.venv-uat\Scripts\python.exe -m pytest -q
```

- Check that the installed MT5 package matches the checkout's pin (previously `5.0.6231`). Run the repo's Phase 2 read-only procedure in `docs/DEPLOYMENT.md` when available. For Telegram tests, use a dedicated UAT bot and your numeric Telegram user ID, and run a single polling process per token.
- In PowerShell, create and edit the private configuration in the UAT checkout.

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
```

- Set `TRADE_MANAGER_ENVIRONMENT=uat`. Do not set `TRADE_MANAGER_PROVIDER` in a new configuration. Set `TRADE_MANAGER_SYMBOL` to the exact broker symbol. Fill the expected identity fields from the dedicated terminal. Use one of the three symbolic account-mode names documented above. Keep the broker password in the terminal.
- For the Telegram run, populate `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_USER_IDS`. Use dedicated UAT cursor and log paths. Set `MT5_PORTABLE` to match the terminal setup.

```dotenv
TRADE_MANAGER_ENVIRONMENT=uat
TRADE_MANAGER_SYMBOL=<exact broker symbol, including suffix>
TRADE_MANAGER_UPDATE_CURSOR=.state/uat-telegram-update-cursor.json
TRADE_MANAGER_LOG_PATH=.logs/uat.log
MT5_TERMINAL_EXE=<installed terminal executable path>
MT5_EXPECTED_DATA_PATH=<observed data folder>
MT5_EXPECTED_LOGIN=<demo login>
MT5_EXPECTED_SERVER=<demo server>
MT5_EXPECTED_ACCOUNT_MODE=<retail_hedging, retail_netting, or exchange>
MT5_EXPECTED_TERMINAL_BUILD=<observed terminal build>
MT5_EXPECTED_PACKAGE_VERSION=5.0.6231
MT5_PORTABLE=false
MT5_INIT_TIMEOUT_MS=60000
# Set only after the sanitized +7200-second UAT observation is verified:
MT5_UAT_TICK_TIMESTAMP_OFFSET_MINUTES=120
MT5_UAT_TICK_TIMESTAMP_OFFSET_SERVER=<exact MT5_EXPECTED_SERVER value>
TELEGRAM_BOT_TOKEN=<dedicated UAT token>
TELEGRAM_ALLOWED_USER_IDS=<your numeric user ID>
```

- Save the file as `.env`. Start the bot from the checkout root. Leave PowerShell open while testing and stop with **Ctrl+C**.

```powershell
.\.venv-uat\Scripts\python.exe -m trade_manager.main
```

## 2. Manual tests on connected MT5 demo

- [ ] **Correct binding.** With the intended demo terminal open, start the app. Verify readiness or the first position read succeeds only for the expected login, server, account mode, terminal build, installation and data paths, exact symbol, and package version.
- [ ] **Populated STATUS.** In your allowlisted private chat send `/status` and `/start`. Both immediately return the same fresh basket summary: side or Mixed BUY/SELL, exact symbol, count, total lots, signed floating P/L, SL, active current TP levels, and cost-adjusted basket BE or an explicit unavailable result. Current TP levels must match applied positions, not a plan. Where actions are enabled, the final response includes the persistent reply keyboard; it does not include an inline preview or Confirm button. Distance displays in price units until a pip-size convention is verified. Record this as blocked if no populated fixture is available.
- [ ] **Exact symbol and empty result.** If the terminal has unrelated positions, verify those are excluded. When no positions match, expect the empty response rather than a connection error.
- [ ] **Fresh read.** Send `/status` twice when MT5's values have changed and compare each result with the terminal at that time. Do not place an order to create a test fixture.
- [ ] **Read-only checks first.** Complete the Phase 2 identity, data-path, symbol, populated/empty, disconnect/recovery, and cursor checklist before any demo write. `/status`, `/risk`, and `/calc` use the bound broker and never fall back to fixtures. `/risk` reports actual account fields, but stop-out and margin-call price estimates remain unavailable when other exposure or future used-margin behavior is not modeled. It must use `margin_so_so` for stop-out and keep `margin_so_call` separate. `/calc` reports its broker-calculated floating estimate, current swap, and price-unit distance; commission and fees remain excluded from the broker calculator. Neither command writes.
- [ ] **UAT quote timestamp correction.** If enabling the observed UAT correction, set `MT5_UAT_TICK_TIMESTAMP_OFFSET_MINUTES=120` and `MT5_UAT_TICK_TIMESTAMP_OFFSET_SERVER` to the exact case-sensitive `MT5_EXPECTED_SERVER` value in the private UAT `.env`. Restart the UAT process and confirm logs show raw tick values, applied offset 120, normalized UTC, and age within 0–5 seconds. Verify `/risk` and `/calc` first, then `/tp <price>` and `/sl <price>` previews without Confirm. Production must have no UAT offset settings. Seasonal offset behavior is still pending broker evidence; if normalized quotes become stale/future-dated, leave affected actions blocked.
- [ ] **Unauthorized access.** Test from a non-allowlisted account and from a group. Expect no position data and no actionable panel.
- [ ] **Identity mismatch.** Stop the bot. Temporarily change one expected field at a time, such as build, login, server, data folder, or symbol. Relaunch against the same isolated demo terminal. Expect startup refusal or an unavailable response with no data and no mock fallback. Restore the field and verify a successful read. Do not connect to a live account to test rejection.
- [ ] **Disconnect and recovery.** Follow the isolated terminal disconnect procedure in the deployment guide. Confirm reads report unavailable when the terminal is genuinely disconnected. Restore the connection and verify a fresh read. If the integration automatically reconnects or relaunches the terminal, record what happened and leave the failure case blocked unless reproduced.
- [ ] **Restart and cursor.** Stop and restart using the same UAT cursor file. Confirm handled updates do not produce duplicate replies and a new `/status` works. Verify that logs and failure messages do not expose credentials or private account details.
- [ ] **Cross-instance isolation.** Compare actual data folders when a second instance exists. Mark this blocked if only the UAT instance is available. Record Windows adapter acceptance and Telegram delivery as separate results.

## 2A. Production read-only configuration checks

These are configuration/read-boundary checks for a separately authorized production environment, not part of demo acceptance. Use a separate process, checkout, bot, terminal/data directory, configuration, logs and state paths. Set `TRADE_MANAGER_ENVIRONMENT=prod`; verify the configured terminal, login, server, account margin mode, build, package version, and exact symbol, and verify the connected account is live. If any identity check fails, STATUS must be unavailable and must never show mock fixture data. Do not use a live connection to test mismatch rejection; fake-binding tests cover that case offline. Production action flows must stay unavailable and no position, SL, or TP changes may occur.

## 3. Manual action tests in mock mode

Use a separate checkout or runtime folder, bot configuration, cursor, logs, and journal. Set `TRADE_MANAGER_ENVIRONMENT=local` and `TRADE_MANAGER_SYMBOL=MOCK_GOLD`; omit `TRADE_MANAGER_PROVIDER`. Start the same Python entry point. Use the documented fixture selector or arrange a fixture through test setup. Reinitialize synthetic positions between destructive scenarios such as simulated CLOSE ALL. Preserve any unresolved recovery journal for diagnosis.

## 4. UAT write acceptance (separately authorized demo only)

Do not run this section until Section 2 passes on the isolated Windows demo terminal and the owner explicitly authorizes a demo mutation. Local fake-binding tests are not demo acceptance.

- [ ] Confirm no unresolved journal entry and verify the UAT process/account/symbol once more.
- [ ] Begin with the [first manual `/tp` procedure](docs/COMMAND_MATRIX.md#first-manual-uat-tp-test) using one existing owner-selected demo position and `/tp <TP1>`.
- [ ] Confirm the preview lists only the approved verified-origin ticket(s), saved split, current/proposed TP and unchanged SL. Assert there were no order requests before Confirm.
- [ ] Confirm once. Compare the handler's VERIFIED result with MT5 and a subsequent `/status`. Record Pass/Fail/Blocked per-ticket. Do not retry a rejected or uncertain request; unresolved journal state blocks more writes.
- [ ] Repeat only after the previous action is reviewed, for `/sl`, BE NOW and each close fraction/full-close command individually. Do not test basket or compound cost-adjusted BE; those remain blocked until broker cost attribution is approved and proven.
- [ ] Production writes remain off. No live acceptance is part of UAT.

### Telegram keyboard, help, and confirmation

- [ ] **Persistent action keyboard.** Send `/start` on the iPhone in the authorized private chat. Verify it returns a fresh compact summary and shows four rows: CLOSE ALL | CLOSE 1/3 | CLOSE 1/2; BE NOW | BASKET BE; 30% + BE | 50% + BE; RISK. Broker-blocked buttons remain visible and return a specific reason without a write. TP must not appear. There is no separate Position Actions message to pin.
- [ ] **Same STATUS path.** Send `/status`; verify the same summary format and an updated fresh read, with the persistent keyboard attached only to the final reply. Send `/start` again and confirm it does not create a separate panel or write.
- [ ] **Exact button routing.** Tap an available mutation button. Verify a new preview is posted and the keyboard remains available. No position data is modified and no broker request is sent before the separate inline Confirm button. Tap Cancel and verify no write. Tap RISK and `/risk` separately; both must return the same immediate read-only result. Tap BASKET BE, 30% + BE, and 50% + BE in MT5 mode while broker costs remain unvalidated; each must explain the block and send no write.
- [ ] **Keyboard removal.** In an environment with no enabled action capabilities, send `/start` or `/status` and verify Telegram removes the previously shown action keyboard.
- [ ] **Help.** Send `/help`. Verify syntax for `/start`, `/status`, `/settings`, `/tp <price> [price ...]`, `/sl <price>`, `/risk`, `/calc <signed_amount>`, and all action slash commands, with unavailable features identified for the current environment.
- [ ] **STATUS data cases.** Test multiple positions, an empty basket, and an unavailable provider if fixtures support them. Empty and unavailable must remain distinct; all are immediate and require no confirmation.
- [ ] **Approval.** Exercise Cancel, expiry, duplicate Confirm, restart before Confirm, and a changed position after preview. Expect no action for cancelled, expired, stale, or restarted previews and at most one execution per approval. Try an unauthorized callback if the test harness makes it possible.
- [ ] **Pending recovery.** If fault fixtures are available, simulate a dispatch with an uncertain outcome. Verify the batch stops, later tickets are marked unprocessed, a restart does not replay the action, and unresolved recovery blocks further affected writes while STATUS remains available.

### Close and breakeven

- [ ] **CLOSE 1/3 and CLOSE 1/2.** Start with several ticket sizes. Verify each ticket's planned lot amount and interim remainder respect fixture increments and minima. Confirm and check actual percentages and remaining volumes with STATUS.
- [ ] **CLOSE ALL.** Cancel once and verify positions remain. Run again and confirm. Verify matching positions are gone in the simulator and STATUS is empty.
- [ ] **BE NOW.** With distinct entry prices, verify the preview sets each eligible ticket's SL to its own entry. Confirm existing more-protective stops and TP values are preserved. Include an invalid stop placement case.
- [ ] **BASKET BE.** Test BUY-only and SELL-only baskets separately. Verify the preview shows one shared cost-adjusted price based on every matching ticket, and preserves more-protective stops. Try a fixture with unavailable required costs, then a mixed BUY/SELL fixture. Expect rejection without a confirmable plan in both cases.
- [ ] **30% + BE and 50% + BE.** On fresh 1.00-lot fixtures, verify planned closes of 0.30 and 0.50 lots respectively, subject to valid fixture rules. Confirm and check the close and BE outcomes separately. If fault fixtures exist, verify a short fill keeps SL unchanged, an uncertain close stops the batch, and a failed BE leg does not repeat a verified close.

### TP, SL, risk, and P/L calculator

- [ ] **Settings.** Open `/settings`. Verify default TP1/TP2/TP3 is 50/30/20. Save 50/20/30, restart, verify it persisted, reject invalid values such as 50/30/30, and reset to defaults.
- [ ] **TP assignment.** `/tp` without prices shows usage. On a single BUY ticket, try `/tp 2325`; on two tickets try one target and then two ordered targets. Two targets normalize the first two saved settings weights to 100% (default 50/30 becomes 62.5/37.5). Three targets use the saved split; four or more use equal weights. Every requested target must receive at least one eligible ticket. Confirm the preview shows requested weights and actual lots/percentages, fixed ticket assignments, current → proposed TP, and unchanged SL. Check too-many-target syntax, wrong order, invalid quote direction, changed TP/volume, and newly opened tickets.
- [ ] **Shared SL.** On the authorized demo terminal, use a verified BUY ticket and send `/sl <price>` with a valid shared level. Confirm the reply shows every eligible ticket's current → proposed SL or skip reason. Verify there was no request before Confirm. For the regression retest, use an already-open 0.01-lot BUY near entry 3734.88 only if it is already present and the authorized expected level is 3730; send `/sl 3730`, inspect the preview, and confirm once only if the separate demo-write approval covers it. Verify the returned SL is verified, TP is unchanged, and a fresh `/status` reflects MT5. If preflight cannot be established, expect an explicit unavailable reply and no request.
- [ ] **P/L estimate.** Try positive and negative `/calc` targets in BUY-only and SELL-only fixtures. Confirm direction uses Bid for BUY and Ask for SELL, distance is consistently in price units absent a verified pip size, and the requested amount is total basket P/L in account currency. Test exact equality, a more-negative target below current P/L, missing inputs, mixed sides and invalid input. Confirm no position changes.
- [ ] **Account risk summary.** Send `/risk` with known equity, margin level, free margin, stop-out and margin-call thresholds. Compare factual fields with the selected provider. Check stop-fill P/L at stated SL levels, protected-only wording when some positions lack SL, and Unavailable when all lack SL or required costs are missing. Verify stop-out uses `margin_so_so`, margin call is separately labeled, and any projection becomes unavailable when mixed sides, other exposure or unmodeled margin behavior prevents a reliable estimate. Confirm no position changes.
- [ ] **Mixed sides.** With BUY and SELL open on the configured symbol, run `/basket_be`, `/tp`, `/sl`, `/risk`, and `/calc`. Use valid arguments where necessary. Expect “Action could not be performed: both BUY and SELL positions are open.” Verify no action confirmation or state change.

## 4. Record the result

- [ ] Record Windows offline suite results, MT5 demo adapter results, Telegram delivery and cursor results, and mock trade-action results independently.
- [ ] Mark missing fixture cases or unimplemented commands as blocked and note what would unblock them. Stop the foreground process after testing.
- [ ] Leave broker-backed stop/close execution and Phase 4C evidence pending until separately tested under the deployment guide. Mock estimates and simulated fills are evidence for the fixtures only.
