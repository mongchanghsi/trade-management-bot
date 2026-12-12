# Deployment Plan

## Mac development

Develop on macOS with Python 3.13 and the mock MT5 port. Keep `.env` out of version control. The real MT5 integration executes only on Windows; no assumption is made that MetaTrader5 package works natively on M2.

## Windows VPS layout

Prepare separate non-admin service identities and directories for UAT and production. Each receives its own terminal installation or verified isolated terminal instance, terminal data directory, Python venv, app artifact, bot token, account secret, expected account login/server/trade mode, log directory and Windows service. Restrict ACLs; deny interactive access where operationally feasible; enable patching, time sync, disk encryption and backups of configuration (not live trade-state data).

## MT5 instance isolation

MetaQuotes Python `initialize` supports an executable path and `portable` flag; portable default is false. The terminal data directory is not guaranteed isolated merely by choosing different executable paths. Deployment must verify target terminal's documented launch/data-directory behavior and runtime `terminal_info` data path before implementation is approved. Use explicit isolated portable directories (or another vendor-supported mechanism), separate Windows identities, and confirm UAT logs into demo while production logs into real. Fail startup on any mismatch. Do not assume undocumented command-line flags.

## Python/service setup

Install 64-bit Windows CPython 3.13 and pinned dependencies in independent virtual environments. The selected MetaTrader5 Python package is pinned at `5.0.6231`; PyPI publishes a `cp313-win_amd64` wheel, but package-to-terminal compatibility is not established until the terminal build is exercised on the target host. `TRADE_MANAGER_ENVIRONMENT` selects local mock, UAT demo, or production live STATUS. There is no fallback to mock in `uat` or `prod`. UAT confirmed write handlers are wired through the narrow MT5 executor, but Windows demo acceptance remains pending. `.env.example` documents identity fields and the production flag. `TRADE_MANAGER_PROD_WRITES_ENABLED` defaults false; do not set it true until all action-specific UAT acceptance and separate production approval pass. Do not put account passwords in application config; preconfigure the dedicated terminal under the matching Windows service identity. Run under a service manager with automatic restart only for process failures.

## Environment configuration and migration

Copy `.env.example` to a private `.env` in each environment's checkout. Set exactly one active `TRADE_MANAGER_ENVIRONMENT`: `local`, `uat`, or `prod` (case-insensitive). Legacy `local-mock` normalizes to `local`. Local uses fictional `MOCK_GOLD` fixtures by default and needs neither the MetaTrader5 package nor any MT5 identity fields. UAT and production require Windows, the pinned `mt5-demo` package extra, the exact broker symbol, terminal identity, account mode, build, and a matching account: demo for UAT, live for production. `TRADE_MANAGER_PROD_WRITES_ENABLED` accepts `true`/`false`, defaults false, and is valid only for `prod`. UAT confirmed write handlers are wired, subject to separate Windows demo acceptance and action-specific owner authorization. Production writes remain disabled by default; do not enable the production flag during UAT.

`TRADE_MANAGER_PROVIDER` is optional and deprecated. New `.env` files should omit it. If an older file retains it, accepted case-insensitive values are `mock` (compatible only with `TRADE_MANAGER_ENVIRONMENT=local`) and `mt5-demo` (compatible with `uat` or `prod`). A mismatch rejects startup. Resolve it by deleting the old provider line; select the intended source only with `TRADE_MANAGER_ENVIRONMENT`. If it is retained temporarily, it must agree with that environment.

`MT5_EXPECTED_ACCOUNT_MODE` accepts only these case-insensitive strings; numeric input such as `0`, `1`, or `2` is rejected by the parser:

| Configuration value | Compared with `account_info().margin_mode` | Fake-binding numeric fixture in tests |
|---|---|---:|
| `retail_netting` | `ACCOUNT_MARGIN_MODE_RETAIL_NETTING` | 0 |
| `exchange` | `ACCOUNT_MARGIN_MODE_EXCHANGE` | 1 |
| `retail_hedging` | `ACCOUNT_MARGIN_MODE_RETAIL_HEDGING` | 2 |

The adapter compares the returned mode against constants from the installed MetaTrader5 binding; the numbers above are the test binding's constant values, not accepted `.env` syntax. Account margin mode is separate from account type: UAT additionally requires `account_info().trade_mode` to be demo, while `prod` requires it to be real/live. `MT5_PORTABLE` accepts `true` or `false` case-insensitively (default `false`). `MT5_INIT_TIMEOUT_MS` is a positive integer in milliseconds (default `60000`); the parser enforces greater than zero and defines no upper bound. Relative cursor, log, user-settings, and recovery paths resolve from the process working directory, so use separate checkout/config/path values for each environment.

## UAT tick timestamp correction

The owner supplied repeated sanitized UAT samples for `XAUUSD.s`: `tick.time` and `tick.time_msc` agree after seconds/milliseconds conversion, while the decoded raw tick time is about 7,200 seconds ahead of VPS UTC. One example is raw tick UTC `2026-12-11T19:13:05.175Z` and VPS UTC `2026-12-11T17:13:05.234787Z`; subtracting two hours produces an age of about 60 ms. Windows reported a successful time sync. The repository session did not independently inspect the VPS or captures. The samples support a fixed correction for that specifically configured UAT server at observation time; they do not establish the server timezone rule for all brokers or seasons.

MetaQuotes' Python [`copy_ticks_from` reference](https://www.mql5.com/en/docs/python_metatrader5/mt5copyticksfrom_py) states returned tick data uses UTC, while its [`MqlTick` reference](https://www.mql5.com/en/docs/constants/structures/mqltick) defines `time` and `time_msc` but does not specify a broker-specific offset. The observed UAT data therefore needs broker confirmation. In particular, obtain the exact server's documented timezone/DST schedule and verify the raw tick/UTC pair after any seasonal transition. A shift in server offset leaves quotes future-dated or stale after this fixed correction; validation continues to reject them.

To enable only the observed UAT case, set both of these in the private UAT `.env` after identity verification:

```dotenv
MT5_UAT_TICK_TIMESTAMP_OFFSET_MINUTES=120
MT5_UAT_TICK_TIMESTAMP_OFFSET_SERVER=<exact value copied from MT5_EXPECTED_SERVER>
```

The server match is exact and case-sensitive. Positive 120 means subtract 120 minutes from the decoded raw tick timestamp before age calculation. Omit both settings for the UTC default. The parser rejects nonzero correction outside UAT and rejects a missing or mismatched server pin. No correction is inferred or adjusted from ticks. Raw fields, the applied offset, normalized UTC time, and signed age are logged without account or position identifiers. The same shared validator covers `/risk`, `/calc`, `/tp`, `/sl`, and the STATUS basket BE read. The five-second maximum age is unchanged.

### Restart and read-only verification

After the reviewed application revision is present in the UAT checkout:

1. Stop the UAT bot through its configured Windows service manager or scheduled task. Confirm its configured Python executable is the UAT venv and its application/working directory is this UAT checkout.
2. In that checkout, verify `git rev-parse HEAD` is the reviewed revision and `git status --porcelain` is empty. Activate the configured UAT virtual environment, then run `python -m pytest -q`; do not change production configuration.
3. Set the two UAT offset values above in its private `.env`, with the server pin copied exactly from `MT5_EXPECTED_SERVER`. Keep `MT5_UAT_TICK_TIMESTAMP_OFFSET_*` absent from the production `.env`.
4. Restart the UAT process through the same manager. Run the read-only quote diagnostic supplied in the task handoff or inspect the sanitized `event=mt5_quote_timestamp` log. Confirm `applied_server_offset_minutes=120`, normalized UTC, and signed age from 0 through 5 seconds; do not manually confirm any action.
5. In Telegram, test `/risk` and `/calc` first. If they return verified values, test `/tp <price>` and `/sl <price>` previews without pressing Confirm. Stale or future quotes must remain blocked with no request. Check `/status` still displays the position even if its basket BE line is unavailable.

The service/task name and current Windows process are host-specific; this repository does not define them, so do not substitute an assumed service name. If the server's seasonal offset is unknown or changes, remove/disable the UAT offset until the currently applicable value is verified; quote-dependent actions will fail closed.

## Read-only Windows MT5 identity probe

Use this only on the intended isolated Windows terminal and account. For Phase 2 acceptance, that must be the UAT demo terminal; do not use a live account for a probe unless a production read session has been separately approved. It initializes the specified terminal connection and reads terminal/account metadata only; it does not submit orders, modify SL/TP, or print login/server identifiers. First install the project with the Windows `mt5-demo` extra, open the intended terminal, and set `$terminalExe` to its executable path:

```powershell
$terminalExe = 'C:\MT5-UAT\terminal64.exe'
$portable = $false
$env:TM_PROBE_TERMINAL = $terminalExe
$env:TM_PROBE_PORTABLE = $portable.ToString().ToLowerInvariant()
@'
import os
import MetaTrader5 as mt5

path = os.environ["TM_PROBE_TERMINAL"]
portable = os.environ["TM_PROBE_PORTABLE"].lower() == "true"
if not mt5.initialize(path=path, timeout=60000, portable=portable):
    raise SystemExit("MT5 initialization failed; no identity values collected")
try:
    terminal = mt5.terminal_info()
    account = mt5.account_info()
    version = mt5.version()
    if terminal is None or account is None or version is None:
        raise SystemExit("MT5 identity unavailable")
    margin_modes = {
        mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING: "retail_hedging",
        mt5.ACCOUNT_MARGIN_MODE_RETAIL_NETTING: "retail_netting",
        mt5.ACCOUNT_MARGIN_MODE_EXCHANGE: "exchange",
    }
    trade_modes = {
        mt5.ACCOUNT_TRADE_MODE_DEMO: "demo",
        mt5.ACCOUNT_TRADE_MODE_REAL: "live",
    }
    print("Terminal path:", terminal.path)
    print("Terminal data path:", terminal.data_path)
    print("Terminal build:", version[1])
    print("Account type:", trade_modes.get(account.trade_mode, "unknown"))
    print("Account margin mode:", margin_modes.get(account.margin_mode, "unsupported"))
finally:
    mt5.shutdown()
'@ | .\.venv-uat\Scripts\python.exe -
Remove-Item Env:TM_PROBE_TERMINAL, Env:TM_PROBE_PORTABLE
```

Copy paths/build privately into the environment-specific `.env`; copy the symbolic margin-mode label, never its numeric enum, into `MT5_EXPECTED_ACCOUNT_MODE`. Obtain login and server from the terminal's **File → Login to Trade Account** dialog. Independently locate the executable in **Task Manager → Details → right-click terminal64.exe → Open file location**, and confirm the data directory with **MT5 → File → Open Data Folder**. The probe is a convenience for observing the selected session, not proof of instance isolation or a substitute for the adapter's identity check. Do not place its output in shared logs or repository evidence.

### First Windows UAT session sequence

Run these steps on the intended Windows x64 host, in order. This prepares and verifies the application before any MT5 connection is attempted:

1. Install/verify 64-bit CPython 3.13, then create a fresh project virtual environment in PowerShell:

   ```powershell
   py -3.13 --version
   py -3.13 -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python --version
   ```

   Confirm that `python --version` reports Python 3.13 and that the interpreter is 64-bit before continuing.
2. Install the pinned project test and Windows demo dependencies:

   ```powershell
   python -m pip install --upgrade pip
   python -m pip install -e ".[dev,mt5-demo]"
   python -m pip show MetaTrader5
   ```

   Confirm the installed MetaTrader5 package is `5.0.6231`. This establishes package installation only, not terminal compatibility.
3. Run the complete offline suite before configuring or initializing MT5:

   ```powershell
   python -m pytest -q
   ```

   Tests use the fake MT5 binding and Telegram network guards. A passing run is not Windows terminal or broker acceptance.
4. Privately configure and launch the dedicated UAT demo terminal under the UAT Windows identity. Set its isolated executable/data directory, demo account, exact broker symbol and expected identity values in a private environment file. Never copy credentials or identifiers into repository evidence. Do not configure or connect a production/live account.
5. Run the [Phase 2 Windows demo acceptance checklist](#phase-2-windows-demo-acceptance-checklist). Record sanitized evidence and keep acceptance pending until each applicable check is completed and reviewed. Run Phase 4C evidence collection only after Phase 2 passes.

The repository excludes `.env` and environment-specific `.env.*` files while retaining the safe `.env.example` template. Keep virtual environments, local logs, cursor state, recovery journals, and generated caches out of the handoff and version control.

## Phase 2 Windows demo acceptance checklist

**Owner must supply these exact UAT values before running the checklist:**

- Broker and exact XAUUSD symbol name as shown in Market Watch (suffix included).
- Demo account login and exact server string (provided privately in UAT configuration; do not paste into repository or review logs).
- Account mode: `retail_hedging`, `retail_netting`, or `exchange`.
- MT5 terminal executable path, terminal data path observed from the actual terminal's **File → Open Data Folder**, terminal version/build, and selected CPython 3.13 patch version/Windows build.
- Confirm `MetaTrader5==5.0.6231` is installed from its `cp313-win_amd64` wheel. The PyPI release has no provenance metadata; verify and archive the package hash through the deployment supply-chain process.

**Run manually on the isolated Windows UAT host only. Never use a production/live terminal. Automated tests must not submit trades.**

1. Install UAT terminal in its dedicated directory and run it as the dedicated UAT Windows identity. Record its executable location and runtime terminal `path` and `data_path`; compare them to UAT config and prove they differ from production's. Two terminals must not share an installation directory. MetaQuotes portable mode stores writable terminal data in the installation directory and needs write permissions; main mode stores data under the Windows user profile. Choose the mode supported by the host ACLs and set `MT5_PORTABLE` accordingly. `initialize(path, portable=...)` alone is not evidence of data-path separation.
2. Configure the terminal manually with the demo account only. Set `TRADE_MANAGER_ENVIRONMENT=uat` and all expected identity fields; do not set the deprecated provider selector. Start the process and confirm logs omit the account login, credentials, and position details. Change a test config value one at a time (expected login, server, data path, account mode, build) and verify the adapter returns unavailable without invoking position retrieval; restore correct values.
3. Verify exact symbol availability using the broker's exact Market Watch name. If no position exists, send `/status`; verify a distinct zero-position result. Manually prepare a small demo position outside this application; confirm STATUS returns only that exact symbol, shows one symbol/count header and per-position direction/lots/entry/SL/TP/floating P/L, and never emits fixture labels. Ticket, current price, commission and swap remain available in the underlying snapshot but are intentionally omitted from the STATUS display.
4. Stop/disconnect the UAT terminal. A newly issued `/status` must report unavailable, not empty and not cached positions. Restore the same terminal/account/data path; a subsequent `/status` must perform a fresh read and recover. Change terminal account or point config at a wrong path and confirm there is no position disclosure.
5. Confirm a stale STATUS callback from an older bot process is rejected without any position read. Confirm `.state` cursor persistence; duplicate/replayed update IDs remain unprocessed after restart. A crash after cursor persistence but before handler processing may drop an update; issue a new `/status` request. Mutation confirmation restart behavior remains separate and is still process-local.
6. Record redacted logs/test evidence and reviewer signoff. Keep Phase 3 disabled. Live Telegram delivery is a separate operational verification requiring an approved UAT bot token and authorized user; Phase 2 adapter tests alone do not establish it.

Acceptance remains **pending** until this checklist is run and evidence is reviewed. This repository has no Windows host/broker UAT evidence.

## Future action-specific Windows demo write acceptance

**Wired; broker acceptance pending.** UAT handlers can preview and dispatch `/tp` batch, `/sl`, BE NOW, CLOSE ALL, CLOSE 1/3, and CLOSE 1/2 through `MT5TradeExecutor`. Offline fake-binding tests do not authorize or substitute for Windows demo checks. First complete the Windows host setup above, configure only the isolated UAT demo `.env`, install `.[dev,mt5-demo]`, and pass the full offline suite. Then pass every Phase 2 identity/read-only check and obtain separate owner authorization for the exact demo action and existing position before any real write. Do not create/close/modify positions from automated tests. Basket BE and cost-adjusted compound BE remain blocked until broker cost evidence passes; production writes remain disabled.

For UAT acceptance, verify each wired action separately: `/tp <TP1> <TP2> <TP3>`, `/sl <price>`, `/be_now`, `/close_all`, `/close_third`, `/close_half`. Basket/compound BE commands remain unavailable pending cost evidence. For each action, capture the redacted preview; confirm once; verify the exact approved ticket set; compare fresh position state plus correlated order/deal result; confirm the unchanged SL/TP field; test cancel, expiry, duplicate callback, stale manifest, broker rejection, and uncertain dispatch using fake bindings. For an actual demo mutation, use one owner-selected existing position, manually confirm expected volume/price, run only the separately approved command, then reconcile MT5 history and fresh position state. Never repeat an uncertain write. Any command without action-specific passing evidence remains disabled. Keep `/risk`, `/calc`, and `/status` read-only. Production flag remains false.

## Phase 4C Windows demo broker-evidence checklist (read-only collection)

**Status: pending. Documentation only; no broker evidence has been collected.** Run this section only after the applicable Phase 2 checklist above has passed on the isolated Windows UAT demo account. Phase 2 must establish the host/runtime/package, terminal and account identity, exact broker symbol, account mode, terminal/data-directory binding, read-only STATUS behavior, exact-symbol filtering, empty versus unavailable behavior, and disconnect/recovery. Do not infer these from fake-binding tests. Record the Phase 2 evidence ID and reviewer disposition here before starting broker-cost observations.

Keep Windows update-cursor verification and live Telegram delivery as separate acceptance rows. Neither establishes broker cost behavior; this checklist does not change their pending verdicts. Use an already-open demo position and existing terminal/account history when available. Do not open, close, or modify a position to make a fixture. If required history or position examples do not exist, record the case as **Pending — fixture unavailable**; do not manufacture evidence.

### Evidence handling rules

- Collect in the UAT demo terminal only. Confirm the active account and terminal identity through the Phase 2 checks before observing account or position data. Never connect production/live for comparison.
- Record an evidence ID, UTC observation time, exact configured symbol, environment, terminal build, Python/package version, data source (terminal specification, existing position, account history, broker schedule, or approved read), observation, and reviewer. Record only pass/fail/pending plus a redacted summary in repository documents.
- Do not record account login, server credentials, bot token, raw position ticket, full user-profile paths, screenshots with account balances, or unredacted history exports. Use a locally held, ACL-restricted evidence file; redact account/ticket identifiers and replace them with stable per-session hashes if correlation is needed. Repository review logs contain evidence IDs and sanitized findings only.
- Separate **observed configuration** (what the terminal currently displays or returns) from **behavioral proof** (what the broker accepts or returns after an action). A symbol property or prior successful update does not prove the broker will accept a proposed stop now.
- Read-only evidence collection must not send an order, close, partial close, SL change, or TP change. Any behavioral check that requires a stop update is **Pending — separate owner authorization required** and is not part of this collection session.

### Minimum Windows setup for the first demo session

- Intended Windows x64 UAT host; CPython 3.13 x64; installed project test dependencies and pinned `MetaTrader5==5.0.6231`; record actual versions/builds.
- Dedicated demo-only MT5 terminal with isolated executable/data directory, privately configured demo login/server, expected demo trade mode and account mode; exact broker XAUUSD symbol and account currency. Phase 2 identity/data-path checks must pass before Phase 4C observations.
- Private UAT configuration available locally with expected identity fields and credentials never copied into repository evidence. No production terminal/account is needed or permitted. No Telegram bot is required for this read-only broker evidence session; Windows cursor and live delivery remain separate checks.
- An already-open demo XAUUSD position and/or relevant completed demo history are useful evidence fixtures, but must already exist. If absent, record affected rows as pending; do not create or alter a fixture from this application or during this checklist.

### Phase 4C evidence matrix

| Evidence item | What to observe | Evidence source and redacted record | Acceptance and when to remain pending |
|---|---|---|---|
| Entry commission, other fees, and swap attributable to remaining volume | For existing XAUUSD positions, distinguish opening charges, holding charges, accrued swap, and charges already associated with previously closed volume. Capture sign, currency, timestamp, deal/position relationship and any broker allocation rule. Compare position-level swap with history swap to detect overlap. Do not assume a total commission/fee is proportional to remaining volume. | Read the terminal's existing account history and current position display manually. If later approved, collect `history_deals_get(position=POSITION_IDENTIFIER)` output through a narrowly scoped read path. Record field names, signs, currency, source/scope, allocation method and redacted evidence IDs; never copy raw tickets/login/history. | Pass only when the broker's source and allocation meaning are documented for the remaining volume, including after a historical partial close, with no overlap/double count. Pending if history is absent/incomplete, costs cannot be associated with the stable position identity, a component is unclassified, current position values overlap deal history, or allocation to the remainder is uncertain. Missing does not mean zero. |
| Estimated exit commission and fees | Identify XAUUSD closing tariff by side, volume tier, minimum charge, account type, fee categories, currency and timing. Observe charges on existing completed demo history where available; do not infer from an opening charge unless the broker schedule says it is symmetric. | Broker's published contract/tariff for the exact account type plus existing completed demo deal records or statements. Store a redacted tariff excerpt/reference and a small sanitized calculation table, not a full statement. | Pass only when each required exit cost can be computed for the remaining volume from an authoritative tariff and existing evidence agrees. Pending if the tariff is absent, tier/minimum/side treatment is unclear, history has no comparable completed example, or a transaction would be required to discover the charge. A new demo close to test the tariff needs separate explicit authorization and is not permitted here. |
| Account currency and non-account-currency costs | Observe the account currency and currency of every cost component. For non-account-currency costs, identify the conversion instrument/source, rate side, timestamp, freshness and rounding convention used by the broker or approved cost model. Keep broker-calculated price P/L separate from fee conversion. | Account currency from the terminal/account display and broker account documentation; cost currency from existing history or tariff. If approved later, `order_calc_profit` may provide price-based P/L in account currency, but does not convert or classify commission/fees/swaps. Redact account identifiers and balances. | Pass for account-currency-only modeling only when required costs are actually in that currency. Conversion remains pending until source, timing, side and rounding are approved and supported by broker evidence. If any required cost is in another currency and conversion is unresolved, BE remains unavailable. |
| Quote timestamp and freshness | The adapter now reads `symbol_info_tick` for broker analysis and trade preflight. Compare raw `time` and `time_msc` against synchronized VPS UTC over repeated samples; record timezone basis, age, and applied UAT offset. | Sanitized UAT samples report `time` and `time_msc` agree, decode about +7200 seconds from UTC, and Windows reports successful synchronization. The app offers only the explicit exact-server UAT +120-minute correction; record raw fields, normalized UTC, host UTC, signed age and limit without identity/position fields. | Current samples support the configured UAT correction, but broker confirmation of the server timestamp convention and whether the offset changes seasonally remains pending. The five-second check remains after normalization; stale/future samples must fail closed. Production remains UTC and has no UAT correction. |
| Tick grid, point, digits, contract currencies and calculation mode | Observe exact XAUUSD symbol properties for trade tick size, point, digits, contract size, profit/margin currencies and calculation mode. Compare a few observed quote prices with the displayed tradable increments. Distinguish `SYMBOL_TRADE_TICK_SIZE` from `SYMBOL_POINT` and do not infer a grid origin from digits. | Terminal Symbol Specification / Market Watch specification for the exact configured symbol. The present adapter calls `symbol_info` only to confirm the returned `name` equals the configured symbol; it does not expose these fields to application code. Record property names/values and observation time in a redacted table. | Pass as configuration evidence only when all required properties are visible and internally consistent for the exact symbol. Pending if any field is missing or only a generic product specification is available. Observing a tick grid does not prove the broker will accept a particular rounded stop. |
| Price-based P/L calculation | Compare hypothetical open-to-close calculations for existing demo position side, volume, entry price and several hypothetical prices against an approved independent reference, while ensuring no transaction is submitted. | Current adapter does not expose `order_calc_profit`. Adding this read requires explicit owner approval and a narrowly scoped API change; if approved in a later implementation, use read-only comparison cases and redact identity/position identifiers. The MetaQuotes method estimates price-based account-currency P/L and does not establish fee allocation or eventual fill. | Pending until owner approves the additional read and the implementation/review is complete. Even after comparison, broker fee/commission/swap allocation and actual stop execution remain open. Do not call it from this checklist's current application. |
| Stop-level and freeze-level configuration | Observe the symbol's stop and freeze distance values, units, current Bid/Ask, current SL, candidate-price calculation and broker rules for boundary comparisons. Record whether the terminal exposes zero or nonzero values; zero alone is not proof that all stop placements are accepted. | Symbol Specification values (or later approved `symbol_info` field exposure) and timestamped, redacted terminal observations. State clearly whether each item is a property observation or an inference. | Pass only for the observed configuration fields. Equality/boundary semantics and server-side acceptance stay pending unless independently documented by the broker or validated through separately authorized demo mutation. A displayed value cannot prove how the server evaluates the boundary. |
| SL modification, TP preservation, and server acceptance | A real broker response to a proposed SL change, followed by fresh position inspection for ticket/volume/SL/TP, is required to prove the server accepts the stop and that TP/position state is preserved. This is a mutation, even if the stop only becomes more protective. | No read-only evidence can establish this behavior. If later authorized, use a dedicated demo-only procedure, an existing owner-selected position, one exact preapproved candidate, a broker-capable durable recovery design (the Phase 3C mock journal is insufficient), and fresh verification; document response and post-state without identifiers. Do not attempt during this evidence-collection phase. | **Pending — requires separate explicit owner authorization, reviewed implementation, and a dedicated demo procedure.** No SL or TP update is permitted as part of this checklist. Do not enable real BE based on mock results, metadata, or manual UI inspection alone. |

### Read capability and approval boundary

The current `WindowsMT5PositionProvider` can establish configured terminal/account identity, exact configured symbol availability, and fresh exact-symbol position snapshots. It maps ticket, symbol, side, volume, entry/current price, SL, TP, floating P/L and swap; commission is deliberately unavailable. It does not return account currency, quote ticks/timestamps, detailed symbol contract fields, deal history, or calculated hypothetical P/L. The provider's `symbol_info` call is only an exact-name availability check; it does not expose the specification to callers. See `src/trade_manager/mt5_provider.py`.

Owner approval is required before adding `history_deals_get(position=POSITION_IDENTIFIER)` or `order_calc_profit(...)` to the application read allowlist, as recorded in the Phase 4A specification and Decisions log. A history read may expose associated deal fields, but alone it cannot establish completeness, allocation of historical costs to current remaining volume, whether position-level swap overlaps deal history, or an unknown broker tariff. A profit calculation may estimate price-based P/L in account currency, but alone it cannot establish commissions, fees, conversion of those costs, actual fill price, quote freshness policy, or server acceptance of a stop. No new MT5 reads are implemented by this checklist.

### Phase 4C evidence session exit criteria

1. Phase 2 read-only Windows checklist is passed and reviewed first. Phase 2 failures stop this sequence.
2. Each evidence-matrix row has a sanitized evidence ID and a `Pass`, `Fail`, or `Pending` result. A pending component keeps the corresponding BE capability disabled; do not average a missing value to zero.
3. Record which owner approvals are still needed, which broker evidence is unavailable, and the next smallest evidence action. Keep BE commands and all MT5 mutations disabled.
4. Record Windows cursor verification and live Telegram delivery in their own acceptance rows and verdicts; neither is implied by Phase 2 adapter checks or this Phase 4C collection.

The current verdict remains **Phase 4C broker acceptance pending**. Passing this read-only collection would document available cost and specification evidence; it would not authorize a stop update or enable broker-backed BE.

## CI/CD and deployment security

- `uat`: push runs static checks/tests; successful protected-branch build produces immutable artifact; VPS pull agent downloads via narrowly scoped GitHub App/token, verifies checksum/signature and deploys UAT. No unrestricted inbound VPS access or broad VPS administrator credential in GitHub Actions.
- `master`: PR runs tests/quality checks; reviewed merge starts production workflow. A protected GitHub Environment imposes manual approval before artifact promotion. Promote the same reviewed artifact where possible.
- Alternatives requiring evaluation: self-hosted runner on VPS (smaller setup but workflow code executes on that host; isolated low-privilege runner, labels and no untrusted PR jobs mandatory) versus outbound polling deployment agent (preferred recommendation) versus tightly scoped WinRM/SSH deployment from hosted runner (network exposure/credential implications).
- Protect branches, require reviews/checks, pin third-party Actions by commit SHA, least-privilege workflow permissions, avoid secrets in PR contexts, use OIDC or short-lived scoped credentials when the provider supports it.

## Logs, monitoring, recovery

Separate rotating logs with restricted ACLs. Alert on service down, MT5 disconnect, account mismatch, repeated verification failures, disk exhaustion, and unknown execution outcomes. Recovery: stop command intake; inspect redacted logs and terminal/account state manually; never replay an uncertain action; restart only after identity and state checks. Maintain a tested rollback to previous immutable application artifact without reverting MT5 state.

In local mock mode, keep the simulated close journal at a private, writable path separate from `.state` Telegram update-cursor storage if that is operationally clearer; configure it with `TRADE_MANAGER_CLOSE_JOURNAL_PATH`. Restrict journal ACLs because it contains actor/chat metadata and command intent, but no credentials or position database. Do not back up or restore it as though it were authoritative trade state. A corrupt or unresolved journal blocks mock closes while STATUS remains available. The macOS atomic-write tests do not validate Windows filesystem durability; before any Windows mock service use, exercise flush/replace behavior and service-account ACLs. The Phase 3C journal is mock-only and is not the future broker recovery journal acceptance.

## Official references

- MetaQuotes [Python `initialize`](https://www.mql5.com/en/docs/python_metatrader5/mt5initialize_py) documents terminal executable path, account parameters and `portable` mode. This does not by itself prove two instances are isolated; target-host testing remains mandatory.
- MetaTrader 5 [Platform Start](https://www.metatrader5.com/en/terminal/help/start_advanced/start) documents main and portable data locations, the `/portable` launch option, writable-folder conditions, and that two copies cannot run from the same directory.
- MetaTrader5 [`5.0.6231` PyPI release](https://pypi.org/project/MetaTrader5/5.0.6231/) lists a `cp313-win_amd64` wheel. Compatibility with the eventual broker terminal build remains a Windows UAT gate.
- GitHub Actions [deployment environments](https://docs.github.com/en/actions/deployment/targeting-different-environments/using-environments-for-deployment) support protection rules/required reviewers; [self-hosted runner security](https://docs.github.com/en/actions/security-for-github-actions/security-guides/security-hardening-for-github-actions#hardening-for-self-hosted-runners) describes persistent runner risk.
- Telegram [Bot API](https://core.telegram.org/bots/api) and `python-telegram-bot` [Application v22.1](https://docs.python-telegram-bot.org/en/v22.1/telegram.ext.application.html) are the planned interface references.

