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
TELEGRAM_BOT_TOKEN=<dedicated UAT token>
TELEGRAM_ALLOWED_USER_IDS=<your numeric user ID>
```

- Save the file as `.env`. Start the bot from the checkout root. Leave PowerShell open while testing and stop with **Ctrl+C**.

```powershell
.\.venv-uat\Scripts\python.exe -m trade_manager.main
```

## 2. Manual tests on connected MT5 demo

- [ ] **Correct binding.** With the intended demo terminal open, start the app. Verify readiness or the first position read succeeds only for the expected login, server, account mode, terminal build, installation and data paths, exact symbol, and package version.
- [ ] **Populated STATUS.** In your allowlisted private chat send `/status`. Expect an immediate compact list with no action buttons or confirm prompt. Compare direction, lots, entry, SL, TP, floating P/L, and count against MT5 for all matching positions. P/L can move between checks. Record this as blocked if no populated fixture is available.
- [ ] **Exact symbol and empty result.** If the terminal has unrelated positions, verify those are excluded. When no positions match, expect the empty response rather than a connection error.
- [ ] **Fresh read.** Send `/status` twice when MT5's values have changed and compare each result with the terminal at that time. Do not place an order to create a test fixture.
- [ ] **Read-only checks first.** Complete the Phase 2 identity, data-path, symbol, populated/empty, disconnect/recovery, and cursor checklist before any demo write. `/status`, `/risk`, and `/calc` use the bound broker and never fall back to fixtures. `/risk` may correctly return Unavailable because the future used-margin model is not validated; `/calc` states known swap and excludes commission/fees.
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
- [ ] Begin with the [first manual `/tp` procedure](docs/COMMAND_MATRIX.md#first-manual-uat-tp-test) using one existing owner-selected demo position and `/tp <TP1> <TP2> <TP3>`.
- [ ] Confirm the preview lists only the approved verified-origin ticket(s), saved split, current/proposed TP and unchanged SL. Assert there were no order requests before Confirm.
- [ ] Confirm once. Compare the handler's VERIFIED result with MT5 and a subsequent `/status`. Record Pass/Fail/Blocked per-ticket. Do not retry a rejected or uncertain request; unresolved journal state blocks more writes.
- [ ] Repeat only after the previous action is reviewed, for `/sl`, BE NOW and each close fraction/full-close command individually. Do not test basket or compound cost-adjusted BE; those remain blocked until broker cost attribution is approved and proven.
- [ ] Production writes remain off. No live acceptance is part of UAT.

### Telegram panel and confirmation

- [ ] **Panel.** Send `/start` in an authorized private chat and pin the Position Actions message. Verify the inline rows are **CLOSE ALL | CLOSE 1/3 | CLOSE 1/2**, **BE NOW | BASKET BE**, and **30% + BE | 50% + BE**. Verify the TP button is absent. Tapping actions opens separate previews and the pinned panel stays reusable.
- [ ] **STATUS.** Send `/status`. Verify all matching positions appear immediately in compact blocks with a SIMULATED header. Test multiple positions, an empty basket, and an unavailable provider if fixtures support them. There should be no confirmation or inline action keyboard.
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
- [ ] **TP assignment.** On an all-BUY fixture around 2312, send `/tp 2325 2330 2335`. On an all-SELL fixture around 2312, try `/tp 2305 2300 2295`. Adjust test prices to your fixture if necessary. Verify the bot infers the side and assigns whole tickets without asking you to pick one. With 0.50, 0.30, and 0.20 lots at the default split, expect one matching ticket per target. With uneven sizes or fewer tickets, check actual percentages and explicit empty targets. Confirm the approved scope is a simulated plan unless the checkout explicitly implements simulated TP application. Test invalid price order, changed TP or volume, and a newly opened ticket before confirmation.
- [ ] **Shared SL.** Enter one valid price with `/sl <price>` for a BUY-only fixture, then for a SELL-only fixture. Preview and confirm. Verify all applicable simulated tickets change to the same SL, TP stays the same, and a more-protective stop is skipped. Try malformed input, wrong-side or off-grid pricing, and a stale preview.
- [ ] **P/L estimate.** Try `/calc 100` and `/calc -100` in both BUY-only and SELL-only fixtures. Compare estimates with the fixture P/L model and verify the command targets total floating P/L in account currency. Test an already-met target, missing inputs, and invalid input. Confirm no position changes.
- [ ] **Margin-call estimate.** Send `/risk` on fixtures with known equity, used margin, and margin-call threshold. Compare the estimate with a hand calculation using the documented fixture model. Check display of threshold type and assumptions. Test missing inputs, other exposure the model cannot account for, and an account already at the threshold. Expect an explicit unavailable or already-at-threshold result as applicable. Confirm no position changes.
- [ ] **Mixed sides.** With BUY and SELL open on the configured symbol, run `/basket_be`, `/tp`, `/sl`, `/risk`, and `/calc`. Use valid arguments where necessary. Expect “Action could not be performed: both BUY and SELL positions are open.” Verify no action confirmation or state change.

## 4. Record the result

- [ ] Record Windows offline suite results, MT5 demo adapter results, Telegram delivery and cursor results, and mock trade-action results independently.
- [ ] Mark missing fixture cases or unimplemented commands as blocked and note what would unblock them. Stop the foreground process after testing.
- [ ] Leave broker-backed stop/close execution and Phase 4C evidence pending until separately tested under the deployment guide. Mock estimates and simulated fills are evidence for the fixtures only.
