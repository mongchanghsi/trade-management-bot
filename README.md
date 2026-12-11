# XAUUSD Telegram Trade Manager

Trade-management-only Telegram application for reviewing and managing existing XAUUSD positions in MetaTrader 5 (MT5). The application must never create a position or pending order.

## Objectives

- Read current XAUUSD positions and report their broker-reported state.
- Preview and simulate existing-position stop changes and partial/full closes using explicit mock fixtures.
- Require user allowlisting for every command. STATUS returns a fresh snapshot immediately in the authorized private chat; all close and breakeven operations still require explicit confirmation.
- Run as an isolated Python 3.13 process alongside a dedicated MT5 terminal on Windows.

## Features in scope

`STATUS`, `BE NOW`, `BASKET BE`, `/sl`, `/calc`, `/risk`, `30% + BE`, `50% + BE`, `CLOSE 1/3`, `CLOSE 1/2`, and `CLOSE ALL`. Stop changes and closes run only against explicit mock fixtures; the MT5 adapter remains read-only. See [PRD](docs/PRD.md) and [trade rules](docs/TRADE_MANAGEMENT_RULES.md). No trading entry, signals, dashboard, API, or database.

## Technology

Python 3.13, `python-telegram-bot`, optional MetaTrader5 Python integration on Windows, `pytest`, environment variables plus environment-specific `.env`, and local structured log files. Dependency pins and the precise MT5 package/terminal build pairing are release inputs; see [technical specification](docs/TECHNICAL_SPECIFICATION.md).

## Local development

`TRADE_MANAGER_ENVIRONMENT` selects STATUS data: `local` uses fictional `MOCK_GOLD` mock positions and labels output `SIMULATED`; `uat` uses the Windows MT5 provider after demo-account and terminal identity checks; `prod` requires a verified live account. A separate ticket-scoped MT5 executor is present but is not wired into Telegram commands, so UAT and production command writes remain disabled in this revision. `TRADE_MANAGER_PROD_WRITES_ENABLED` defaults to false and is only a future production gate, not an execution switch by itself. `local-mock` is a legacy alias for `local`; no MT5 package or identity settings are needed locally. See [deployment configuration](docs/DEPLOYMENT.md#environment-configuration-and-migration).

The three-position scenario is the local mock default. To use the original single-position scenario, set this in your private `.env` (keep `TRADE_MANAGER_ENVIRONMENT=local`):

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

For Windows UAT demo, install 64-bit CPython 3.13 and run `python -m pip install -e '.[dev,mt5-demo]'`; set `TRADE_MANAGER_ENVIRONMENT=uat`, exact broker symbol, and all MT5 identity fields. STATUS rejects identity mismatches and never falls back to mock. Production uses a separate Windows checkout, bot, terminal/data directory and `.env`; set `TRADE_MANAGER_ENVIRONMENT=prod` and the expected live identity. Writes default off and no Telegram write commands are currently wired to the MT5 executor. If an old `.env` contains `TRADE_MANAGER_PROVIDER`, remove it; if retained, `mock` must match `local` and `mt5-demo` must match `uat` or `prod`. See the [Windows deployment and identity checklist](docs/DEPLOYMENT.md).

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

./.venv313/bin/python -m trade_manager.main

## Mock TP ladder and per-user settings

In an authorized private chat, `/settings` shows the TP1/TP2/TP3 split (default 50/30/20). Choose **Edit split** and send three positive whole numbers totaling 100, such as `50 20 30`; **Reset to default** restores 50/30/20. Splits are saved by Telegram user ID in `.state/user-settings.json` (override with `TRADE_MANAGER_USER_SETTINGS_PATH`) and survive a bot restart. Invalid entries leave the saved values unchanged.

In local mock mode, `/status` immediately returns fresh exact-symbol positions without buttons. `/start` posts a reusable **SIMULATED · Position Actions** panel in an allowlisted private chat. Its rows are CLOSE ALL / CLOSE 1/3 / CLOSE 1/2; BE NOW / BASKET BE; and 30% + BE / 50% + BE. Each action tap rechecks authorization, reads fresh mock positions, and opens a separate preview with Confirm/Cancel; the panel stays in place. `/tp` and `/settings` remain available as commands. `/basket_be` rejects mixed-side baskets and previews one shared cost-adjusted target for a one-side basket. BE NOW uses exact entry per ticket without cost adjustment; compound BE remains cost-adjusted. `/sl 2305.00` previews a confirmed shared stop; `/calc +25` and `/calc -25` estimate prices for signed basket P/L targets; `/risk` estimates a margin-call threshold price using the fictional account snapshot (1000 USD equity, 1000 USD used margin, 50% equity/used-margin threshold). The risk estimate holds used margin fixed, assumes explicitly zero other exposure, and is not a stop-out estimate. All paths are mock-only and the MT5 adapter remains read-only.

`/tp <TP1> <TP2> <TP3>` creates one batch preview: the bot reads fresh exact-symbol positions, asks BUY or SELL once if both sides are present, then assigns each eligible whole ticket to exactly one target using your saved split. The optimizer minimizes total absolute lot difference from the requested TP1/TP2/TP3 volumes; ties use ascending ticket order and TP1, then TP2, then TP3. It lists opposite-side or otherwise ineligible tickets and flags empty targets or a split that whole tickets cannot match. BUY targets must increase and be above each assigned ticket's fresh mock quote; SELL targets must decrease and be below it. The preview shows each group's price, requested/assigned lots and percentages, and each ticket's current-to-proposed TP. One Confirm/Cancel applies to the batch.

`/tp` with no prices opens a choice between **Batch assign tickets** (guided price entry) and **Single-ticket ladder**. A confirmed batch now applies one simulated TP per assigned ticket to the in-memory fixture; STATUS reflects the changed TP. The separately labeled single-ticket ladder remains a plan-only flow. Neither flow monitors prices or closes positions, and the MT5 adapter is never called in local mode. Batch writes use the local recovery journal and are invalidated on restart.
