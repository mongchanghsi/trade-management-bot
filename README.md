# XAUUSD Telegram Trade Manager

Trade-management-only Telegram application for reviewing and managing existing XAUUSD positions in MetaTrader 5 (MT5). The application must never create a position or pending order.

## Objectives

- Read current XAUUSD positions and report their broker-reported state.
- Preview and run confirmed mock actions locally; route UAT writes only through the ticket-scoped MT5 executor after fresh identity and position checks.
- Require user allowlisting for every command. `/start` and `/status` return the same fresh compact exact-symbol basket summary immediately in the authorized private chat; all close and breakeven operations still require explicit confirmation.
- Run as an isolated Python 3.13 process alongside a dedicated MT5 terminal on Windows.

## Features in scope

`/status`, `/risk`, and `/calc` are read-only in all environments. Basket/status breakeven and `/calc` distances use price units unless a verified pip-size convention is available. Broker stop-out projection stays unavailable when other exposure or future margin behavior cannot be modeled; the mock margin-call estimate is labeled separately. Local mutation commands use the simulator. UAT supports confirmed `/tp` batch, `/sl`, `/be_now`, and CLOSE ALL/1/3/1/2 through a narrow executor. Basket and compound cost-adjusted BE remain blocked in MT5 mode. Production executor wiring is gated by `TRADE_MANAGER_PROD_WRITES_ENABLED=false` by default. No trading entry, pending order, increase, reversal, signals, dashboard, API, or database.

Explicit `/sl` eligibility is evaluated per ticket: BUY stops must be below entry and SELL stops above entry. `/tp` applies the mirrored rule to each ticket-target pair: BUY targets above entry and SELL targets below entry. Equality is skipped. TP allocation uses only valid pairs; if every requested target cannot receive a ticket, the preview is declined before confirmation or any write. Eligible updates still require the existing Confirm step and broker quote/constraint checks.

## Technology

Python 3.13, `python-telegram-bot`, optional MetaTrader5 Python integration on Windows, `pytest`, environment variables plus environment-specific `.env`, and local structured log files. Dependency pins and the precise MT5 package/terminal build pairing are release inputs; see [technical specification](docs/TECHNICAL_SPECIFICATION.md).

## Local development

`TRADE_MANAGER_ENVIRONMENT` selects all data access: `local` uses fictional `MOCK_GOLD`; `uat` requires the verified Windows MT5 demo identity; `prod` requires the verified live identity. There is no mock fallback. UAT command wiring is present but has only offline fake-binding verification; Windows demo execution is still pending. Production writes require the explicit flag and remain off in the supplied configuration. `local-mock` is a legacy alias for `local`; no MT5 package or identity settings are needed locally. See the [command matrix](docs/COMMAND_MATRIX.md) and [deployment configuration](docs/DEPLOYMENT.md#environment-configuration-and-migration).

The three-position scenario is the local mock default. To use the original single-position scenario, set this in your private `.env` (keep `TRADE_MANAGER_ENVIRONMENT=local`):

```dotenv
TRADE_MANAGER_MOCK_SCENARIO=single
```

After changing `.env`, stop the current process with Ctrl+C and restart it from the project directory with `./.venv313/bin/python -m trade_manager.main`. To restore the three-position default, set the value to `multiple` or remove the selector, then restart again. All close operations remain simulated and affect only the in-memory fixture until the process stops.

1. Install Python 3.13 and create a virtual environment:

   ```sh
   python3.13 -m venv .venv
   source .venv/bin/activate
   python -m pip install --upgrade pip
   python -m pip install -e '.[dev]'
   ```

2. Run the offline tests:

   ```sh
   python -m pytest -q
   ```

3. To run the mock bot manually, copy `.env.example` to `.env`, leave `TRADE_MANAGER_ENVIRONMENT=local`, and set your Telegram bot token and personal numeric user ID. Do not set the deprecated `TRADE_MANAGER_PROVIDER` for a new configuration. Then run `python -m trade_manager.main`. Starting that command polls Telegram. Never commit `.env`.

For Windows UAT demo, install 64-bit CPython 3.13 and run `python -m pip install -e '.[dev,mt5-demo]'`; set `TRADE_MANAGER_ENVIRONMENT=uat`, exact broker symbol, and all MT5 identity fields. STATUS, `/risk`, and `/calc` use verified broker reads. Confirmed UAT write flows are wired, but must not be used until Phase 2 Windows read acceptance and separate command-by-command demo approval/evidence pass. Production uses a separate Windows checkout, bot, terminal/data directory and `.env`; `TRADE_MANAGER_PROD_WRITES_ENABLED` must remain `false` unless a later release explicitly authorizes the production gate. See the [Windows deployment and identity checklist](docs/DEPLOYMENT.md).

## Testing

Run unit and safety tests with `python -m pytest -q`. Phase 1 tests use synthetic Telegram updates and a mock provider; Phase 2 adapter tests use an injected fake MT5 binding. They require no bot token, MetaTrader5 package, Telegram call, or MT5 access. No automated test may submit a trade request. See [testing strategy](docs/TESTING_STRATEGY.md).

## Deployment overview

One Windows VPS hosts separate UAT and production Python processes, MT5 terminal data directories, accounts, bot tokens, configuration, service identities, and logs. `uat` is deployed automatically after approved pushes; `master` requires a reviewed PR and production environment approval. See [deployment plan](docs/DEPLOYMENT.md).

## Documentation

- [Product Requirements](docs/PRD.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Technical Specification](docs/TECHNICAL_SPECIFICATION.md)
- [Trade Management Rules](docs/TRADE_MANAGEMENT_RULES.md)
- [Safety and Security](docs/SAFETY_AND_SECURITY.md)
- [Testing Strategy](docs/TESTING_STRATEGY.md)
- [Deployment](docs/DEPLOYMENT.md)
- [Decisions and ADRs](docs/DECISIONS.md)
- [Roadmap](docs/ROADMAP.md)
- [Independent Review Log](docs/REVIEW_LOG.md)
- [Environment command matrix](docs/COMMAND_MATRIX.md)

./.venv313/bin/python -m trade_manager.main

## Mock TP ladder and per-user settings

In an authorized private chat, `/settings` shows the TP1/TP2/TP3 split (default 50/30/20). Choose **Edit split** and send three positive whole numbers totaling 100, such as `50 20 30`; **Reset to default** restores 50/30/20. Splits are saved by Telegram user ID in `.state/user-settings.json` (override with `TRADE_MANAGER_USER_SETTINGS_PATH`) and survive a bot restart. Invalid entries leave the saved values unchanged.

In allowlisted private chats, `/start` and `/status` both read and return a fresh exact-symbol position summary immediately. The final reply includes a persistent Reply Keyboard with CLOSE ALL / CLOSE 1/3 / CLOSE 1/2; BE NOW / BASKET BE; 30% + BE / 50% + BE; and RISK. TP remains slash-only. The panel is shown for local mock and configured UAT/production MT5 modes even when a broker action is currently blocked; each tap rechecks authorization and availability. Available mutations open a separate fresh preview, and only its inline Confirm button can proceed. Blocked actions return a reason without a write. RISK uses the same immediate read-only handler as `/risk`. Production writes remain disabled by default. `/help` lists command syntax and environment availability.

The UAT MT5 setup may explicitly normalize a verified server's raw tick timestamps when its synchronized Windows evidence establishes the known +120-minute difference: in the private UAT `.env`, set `MT5_UAT_TICK_TIMESTAMP_OFFSET_MINUTES=120` and set `MT5_UAT_TICK_TIMESTAMP_OFFSET_SERVER` to the exact, case-sensitive `MT5_EXPECTED_SERVER` value. Positive 120 means subtract 120 minutes from the decoded tick timestamp. Omit both for UTC default; the parser rejects this setting in local and production. This is a UAT-specific observed correction, not a general MT5 timezone rule. Seasonal server behavior still requires broker confirmation, and all quotes must remain within the unchanged five-second age limit after normalization. See [deployment notes](docs/DEPLOYMENT.md#uat-tick-timestamp-correction).

`/tp <TP1> [TP2 ... TPN]` creates a whole-ticket batch preview for one through N eligible positions. One target applies to every eligible ticket. Two targets use the first two saved settings weights normalized to 100% (the default 50/30 becomes 62.5/37.5); three use the saved 50/30/20 split; four or more use equal weights. Every requested target must receive at least one ticket. A deterministic optimizer minimizes total absolute lot deviation, with ties resolved by ascending ticket order then target number. BUY targets must ascend above the fresh quote; SELL targets must descend below it. The preview shows requested weights, actual assigned lots/percentages, each ticket's current-to-proposed TP, and unchanged SL. Confirm applies only the fixed previewed assignments. With no prices `/tp` shows usage; `/tp_single` remains the separately labeled mock-only three-target ladder. Neither flow monitors prices or closes positions, and the MT5 adapter remains read-only in local mode.
