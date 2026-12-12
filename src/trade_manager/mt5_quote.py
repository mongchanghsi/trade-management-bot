"""Shared MT5 tick timestamp normalization and freshness validation."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

LOGGER = logging.getLogger(__name__)
DEFAULT_MT5_MAX_QUOTE_AGE_SECONDS = Decimal("5")


class MT5QuoteTimeError(ValueError):
    """Quote timestamp, local clock, or freshness validation failed."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class MT5QuoteTime:
    timestamp_seconds: Decimal
    age_seconds: Decimal
    raw_time_seconds: Decimal | None
    raw_time_milliseconds: Decimal | None
    applied_server_offset_minutes: int


def validate_mt5_quote_time(
    tick: Any,
    *,
    now_seconds: Any,
    maximum_age_seconds: Decimal,
    server_offset_minutes: int = 0,
) -> MT5QuoteTime:
    """Normalize MT5 epoch timestamps and fail closed outside the age window.

    `MqlTick.time_msc` is preferred to retain subsecond precision. If it is
    missing or invalid, `MqlTick.time` is used. With a zero correction, their
    epoch values are interpreted as UTC. A nonzero correction is passed only
    after the caller verifies the explicitly pinned UAT server. `now_seconds`
    is expected in the UTC epoch-second domain.
    """

    timestamp, raw_time_seconds, raw_time_milliseconds = normalize_mt5_quote_timestamp(
        tick, server_offset_minutes=server_offset_minutes,
    )

    now = _finite_decimal(now_seconds)
    if now is None:
        raise MT5QuoteTimeError("clock_invalid", "quote freshness clock is unavailable")
    if not maximum_age_seconds.is_finite() or maximum_age_seconds <= 0:
        raise MT5QuoteTimeError("limit_invalid", "maximum quote age is invalid")

    age = now - timestamp
    tick_utc = _utc_iso(timestamp)
    current_utc = _utc_iso(now)
    LOGGER.info(
        "event=mt5_quote_timestamp raw_time_seconds=%s raw_time_msc=%s "
        "applied_server_offset_minutes=%s normalized_tick_utc=%s current_utc=%s "
        "signed_quote_age_seconds=%s freshness_limit_seconds=%s",
        raw_time_seconds, raw_time_milliseconds, server_offset_minutes,
        tick_utc, current_utc, age, maximum_age_seconds,
    )
    if age < 0 or age > maximum_age_seconds:
        reason = "future" if age < 0 else "stale"
        LOGGER.warning(
            "event=mt5_quote_freshness_rejected tick_time_seconds=%s tick_time_msc=%s "
            "applied_server_offset_minutes=%s normalized_tick_epoch_seconds=%s "
            "tick_utc=%s normalized_tick_utc=%s current_utc=%s quote_age_seconds=%s "
            "signed_quote_age_seconds=%s freshness_limit_seconds=%s",
            raw_time_seconds, raw_time_milliseconds, server_offset_minutes,
            timestamp, tick_utc, tick_utc, current_utc, age, age, maximum_age_seconds,
        )
        message = "quote timestamp is future-dated" if reason == "future" else "quote is stale"
        raise MT5QuoteTimeError(reason, message)

    return MT5QuoteTime(
        timestamp_seconds=timestamp,
        age_seconds=age,
        raw_time_seconds=raw_time_seconds,
        raw_time_milliseconds=raw_time_milliseconds,
        applied_server_offset_minutes=server_offset_minutes,
    )


def normalize_mt5_quote_timestamp(
    tick: Any,
    *,
    server_offset_minutes: int = 0,
) -> tuple[Decimal, Decimal | None, Decimal | None]:
    """Return normalized epoch seconds plus unchanged raw MT5 time fields.

    A positive explicitly configured server offset is subtracted from the raw
    timestamp. Callers must scope a nonzero value to the verified server.
    """

    if (
        isinstance(server_offset_minutes, bool)
        or not isinstance(server_offset_minutes, int)
        or server_offset_minutes not in {0, 120}
    ):
        raise MT5QuoteTimeError(
            "offset_invalid",
            "server timestamp offset must be zero or the supported UAT correction of 120 minutes",
        )

    raw_time_seconds = _finite_decimal(getattr(tick, "time", None))
    raw_time_milliseconds = _finite_decimal(getattr(tick, "time_msc", None))
    if raw_time_milliseconds is not None and raw_time_milliseconds > 0:
        timestamp = raw_time_milliseconds / Decimal("1000")
    elif raw_time_seconds is not None:
        timestamp = raw_time_seconds
    else:
        raise MT5QuoteTimeError("timestamp_missing", "quote timestamp is unavailable")
    timestamp -= Decimal(server_offset_minutes) * Decimal("60")
    return timestamp, raw_time_seconds, raw_time_milliseconds


def _finite_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _utc_iso(timestamp_seconds: Decimal) -> str:
    try:
        return datetime.fromtimestamp(float(timestamp_seconds), timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return "unrepresentable"
