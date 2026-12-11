# Repository Agent Instructions

## Project boundary

This repository is for a trade-management-only Telegram assistant for existing XAUUSD positions in MT5. Never implement market entries, position increases/reversals, pending orders, signals, strategy execution, close-by, or generic order submission. Confirmed TP updates are permitted only for an existing previewed ticket through the narrow executor, preserving SL. Production writes remain disabled by default. Implementation is authorized only within the user's stated phase scope.

## Safety invariants

- MT5 is source of truth; retrieve fresh state before each action.
- Only expose narrow reads, existing-position SL/TP modification, and existing-position close operations.
- Validate account/environment identity, exact symbol and ticket, volume constraints, and confirmation before every mutation.
- Require authorization for every command. STATUS is read-only and returns a fresh exact-symbol snapshot immediately to the authorized private user; mutation commands require explicit confirmation.
- Never retry an uncertain trade result. Never report success without fresh verification.
- Do not weaken an existing SL. Preserve TP.
- Fail closed when inputs, connectivity, identity, cost attribution, or broker rules are uncertain.
- Tests use mocks; automated tests never trade on real accounts.

## Engineering workflow

Read relevant docs before changing behavior. Use Python 3.13, type hints, PEP 8, pinned dependencies, small functions and structured redacted logs. For each substantial implementation: implement, run requested automated checks, obtain independent specialist review against requirements, fix findings, rerun checks, update docs, and record review evidence in `docs/REVIEW_LOG.md`. MT5 claims require official MetaQuotes documentation; breakeven/volume math requires independent domain review; safety changes require independent QA review.

## Subagents

Codex CLI 0.163.0 is installed; task-specific subagent delegation worked in this initialization session. Project-scoped custom-agent TOML files are defined in `.codex/agents/` for Product Analyst, Software Architect, MT5 Domain Specialist, QA/Safety Engineer, and Code Reviewer, using the documented `name`, `description`, and `developer_instructions` schema. Use them when recognized by the installed client; otherwise use equivalent task-specific subagent prompts. Ask reviewers to identify defects/ambiguities, not merely approve. Record reviewer, scope, findings, severity, corrections and final state. Custom agent instructions do not create separate sandbox permissions.

The custom-agent format and default subagent availability were checked against the [Codex subagents guide](https://learn.chatgpt.com/docs/agent-configuration/subagents). No extra `.codex/config.toml` setting was added because this installed client documents delegation as enabled by default; local task delegation was also successfully exercised.

## Repository hygiene

Keep credentials and `.env` out of version control. Do not add unrequested infrastructure. Changes that enable execution require explicit review of safety and environment isolation.

