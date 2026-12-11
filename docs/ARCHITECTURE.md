# Architecture

## Current real-write status

The read provider remains separate from `MT5TradeExecutor`. The normal application factory injects the executor in UAT and, only when `TRADE_MANAGER_PROD_WRITES_ENABLED=true`, production. UAT command wiring has offline fake-binding integration coverage; Windows demo acceptance remains pending. Production writes remain disabled by default and were not exercised. Basket BE and compound cost-adjusted BE remain blocked in MT5 mode pending broker cost evidence. The factory rejects mismatched provider/executor identity configuration.

## System context

The single Windows process communicates with Telegram Bot API and one specifically configured MT5 terminal/account. MT5 is authoritative for positions. No trading-state database is maintained. A protected local write-ahead action journal stores action IDs and intent/outcome for audit and duplicate suppression; it never mirrors current positions.

```mermaid
flowchart LR
  U[Authorized owner] --> T[Telegram Bot API]
  T --> TI[Telegram interface]
  TI --> AZ[Authorization + confirmation]
  AZ --> CP[Command processor]
  CP --> TE[Trade management engine]
  TE --> BE[Breakeven calculator]
  TE --> VV[Volume validator]
  TE --> EV[Execution verifier]
  TE --> MA[Whitelisted MT5 adapter]
  MA <--> MT[Dedicated MT5 terminal]
  MT <--> BR[Broker trade server]
  CP --> LG[Structured local audit log]
  CFG[Environment config] --> TI
  CFG --> MA
```

## Components

- Telegram interface: commands, inline buttons, callback tokens, confirmations, output formatting. No direct MT5 access.
- Authorization: private-chat and numeric user allowlist checks for every update and callback.
- Command processor: parse exact commands, create immutable preview/action intent, enforce expiry and single use.
- Trade management engine: fresh reads, checks, per-position orchestration, isolated outcomes.
- Breakeven calculator: calculate target price only from supported cost inputs and broker profit model; otherwise return `UNDETERMINED`.
- Volume validator: broker step/min/max checks and minimum remaining-volume checks.
- MT5 connector: a deliberately narrow read/modify-existing-position/close-existing-position port.
- Execution verifier: fresh position and deal state comparison; classify confirmed, failed, partial, or uncertain.
- Configuration/logging: parse environment-specific identity, secrets, limits, paths; emit structured redacted audit records.

## Data flow

Every operation begins with authorization. STATUS performs one immediate fresh read, exact-filters the configured symbol, and reports positions, empty, or unavailable; it has no confirmation or callback read path. Mutation flow adds a position manifest preview → explicit confirmation → fresh re-read/invalidation check → preflight → one permitted operation at a time → independent verification and per-leg report. Phase 2 adds an explicitly selected Windows read-only MT5 provider and still does not require the mutation journal for STATUS.

## MT5 integration design

MetaQuotes documents Python integration as interprocess communication to an MT5 terminal. The Phase 2 adapter calls only `initialize`, `shutdown`, `terminal_info`, `account_info`, `version`, `symbol_info`, and `positions_get(symbol=...)`. The raw optional package is imported only by the Windows adapter and is never passed to the Telegram or application layer. The binding protocol contains no trade submission, stop modification, order, history, or profit-calculation methods. `positions_get` returning `None` is an error; an empty sequence is a valid empty result. Commission remains unavailable because the approved read surface does not establish its position-level value.

Existing positions may be reduced/closed or have SL/TP updated, only through fixed ticket-specific executor methods and explicit confirmed previews. A close request identifies the `position` ticket and opposite direction with a bounded reduction volume. SL changes preserve TP; TP changes preserve SL. Origin CLIENT/MOBILE/WEB is treated as manual and EXPERT as EA; all other/missing reasons are skipped as ambiguous. This mapping requires broker evidence. Netting mutations remain disabled pending no-reversal proof. No API for opening, increasing, reversing, pending orders, or close-by is exposed.

## Environment isolation

Separate bot tokens, Python venv/process/service account, `.env`/secret store, logs, MT5 installation/data directory, and expected account login/server/trade mode. Do not rely on executable paths alone. `initialize` accepts executable path, account login/server, timeout and `portable`; the adapter additionally verifies `terminal_info().path` and `.data_path`, account login/server/demo mode/account margin mode, package version, and terminal build at startup and before/after each read. Portable mode uses the terminal installation folder for data and requires appropriate write access; main mode places data in a per-user data directory. Provision distinct installations or appropriately isolated user/data directories, then verify runtime data paths. Exact VPS paths and broker identifiers remain environment placeholders until UAT is prepared.

```mermaid
flowchart TB
  subgraph VPS[Single Windows VPS]
    subgraph UAT[UAT service identity]
      UA[Python UAT + demo bot token]
      UT[MT5 terminal + isolated data path]
      UE[Expected demo login/server]
      UA --> UT
      UA --> UE
    end
    subgraph PROD[Production service identity]
      PA[Python PROD + live bot token]
      PT[MT5 terminal + isolated data path]
      PE[Expected live login/server]
      PA --> PT
      PA --> PE
    end
  end
```

## Deployment and failures

UAT auto-deploys from protected `uat` after checks. `master` PR checks run before merge; production deploy is a separate protected GitHub Environment approval. Prefer a pull-based updater with narrowly scoped artifact read access and signed/immutable artifacts, initiated by a local service, over exposing unrestricted VPS credentials to hosted Actions. If a self-hosted runner is selected, use isolated least-privilege runner identities and never execute untrusted PR code on it.

Connection loss, stale quote, identity mismatch, malformed metadata, stale preview, or ambiguous response blocks the next action. Multi-position operations continue to independent positions after a clearly failed result, but stop or mark uncertain when an outcome cannot be resolved safely. Never repeat an uncertain close/SL update automatically.

