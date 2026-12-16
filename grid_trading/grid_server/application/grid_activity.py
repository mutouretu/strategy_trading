"""Period activity from completed strategy cycles, without exchange calls."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from ..infrastructure.sqlite_store import SQLiteStore


PERIOD_LIMIT = 50
BEIJING_TIME = timezone(timedelta(hours=8))
BEIJING_OFFSET_SECONDS = 8 * 60 * 60
SUPPORTED_PERIOD_HOURS = (1, 2, 4, 8, 12, 24)


def _period_start(timestamp: int, period_seconds: int) -> int:
    """Align every bucket to the Beijing clock, including calendar days."""
    return (
        (timestamp + BEIJING_OFFSET_SECONDS) // period_seconds * period_seconds
        - BEIJING_OFFSET_SECONDS
    )


def completed_cycle_activity(
    store: SQLiteStore, strategy_id: str, *, period_hours: int = 4,
    now: datetime | None = None,
) -> dict:
    """Return up to 50 finished periods aligned to Beijing time."""

    if period_hours not in SUPPORTED_PERIOD_HOURS:
        raise ValueError("unsupported activity period")
    period_seconds = period_hours * 60 * 60

    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError("now must include a timezone")
    completed_end = _period_start(int(current.timestamp()), period_seconds)
    started_at = store.get_first_started_at(strategy_id)
    periods: list[dict] = []
    if started_at is not None:
        started = datetime.fromisoformat(started_at)
        first_start = max(
            completed_end - PERIOD_LIMIT * period_seconds,
            _period_start(int(started.timestamp()), period_seconds),
        )
        if first_start < completed_end:
            start_utc = datetime.fromtimestamp(first_start, timezone.utc)
            end_utc = datetime.fromtimestamp(completed_end, timezone.utc)
            counts = {
                start: 0 for start in range(first_start, completed_end, period_seconds)
            }
            for event in store.list_cycle_closure_events(
                strategy_id,
                start_utc.isoformat(timespec="seconds"),
                end_utc.isoformat(timespec="seconds"),
            ):
                if (
                    event["event_type"] == "EXIT_ENDED"
                    and event["payload"].get("action") != "cycle_closed"
                ):
                    continue
                bucket = _period_start(
                    int(datetime.fromisoformat(event["created_at"]).timestamp()),
                    period_seconds,
                )
                if bucket in counts:
                    counts[bucket] += 1
            periods = [
                {
                    "started_at": datetime.fromtimestamp(
                        start, BEIJING_TIME,
                    ).isoformat(timespec="minutes"),
                    "completed_cycles": count,
                }
                for start, count in counts.items()
            ]
    return {
        "strategy_id": strategy_id,
        "period_hours": period_hours,
        "timezone": "Asia/Shanghai",
        "periods": periods,
    }


def break_even_activity(
    store: SQLiteStore, strategy_id: str, *, period_hours: int = 4,
    now: datetime | None = None,
) -> dict:
    """Pair cycle counts with the mean of valid hourly samples per period."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError("now must include a timezone")
    activity = completed_cycle_activity(
        store, strategy_id, period_hours=period_hours, now=current,
    )
    periods = activity["periods"]
    if not periods:
        return activity
    first_start = datetime.fromisoformat(periods[0]["started_at"])
    completed_end = datetime.fromisoformat(periods[-1]["started_at"]) + timedelta(
        hours=period_hours,
    )
    samples = store.list_break_even_samples(
        strategy_id,
        first_start.astimezone(timezone.utc).isoformat(timespec="seconds"),
        completed_end.astimezone(timezone.utc).isoformat(timespec="seconds"),
    )
    prices_by_period: dict[int, list[Decimal]] = {}
    for sample in samples:
        bucket = _period_start(
            int(datetime.fromisoformat(sample["hour_start_utc"]).timestamp()),
            period_hours * 60 * 60,
        )
        prices_by_period.setdefault(bucket, []).append(Decimal(sample["estimated_price"]))
    for period in periods:
        bucket = int(datetime.fromisoformat(period["started_at"]).timestamp())
        prices = prices_by_period.get(bucket, [])
        period["estimated_price"] = str(sum(prices) / len(prices)) if prices else None
        period["sample_count"] = len(prices)
    return activity


def four_hour_break_even_activity(
    store: SQLiteStore, strategy_id: str, *, now: datetime | None = None,
) -> dict:
    """Keep the existing four-hour application entry point."""
    return break_even_activity(store, strategy_id, now=now)
