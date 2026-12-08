"""Read-only health information for the installed GTFS timetable."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter

from app.core.config import DB_PATH
from app.gtfs.updater import (
    _check_interval,
    _installed_valid_until,
    _read_feed_version,
    _read_metadata,
)

router = APIRouter()
VIENNA = ZoneInfo("Europe/Vienna")


def timetable_status(
    db_path: Path = DB_PATH,
    *,
    now: datetime | None = None,
    metadata_path: Path | None = None,
) -> dict:
    """Does not download, write files, or modify the installed database."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone aware")
    db_path = Path(db_path)
    state_path = metadata_path or db_path.with_suffix(".gtfs-state.json")
    state = _read_metadata(state_path)
    installed = _read_feed_version(db_path)
    end = _installed_valid_until(db_path, installed)

    if end is None:
        status = "unavailable"
        days_until_expiry = None
        hours_until_expiry = None
    else:
        # GTFS dates identify service days. Do not mark the last day as expired
        # at the *beginning* of that day.
        expiry = datetime.combine(end + timedelta(days=1), time.min, tzinfo=VIENNA)
        seconds_left = (expiry.astimezone(timezone.utc) - now.astimezone(timezone.utc)).total_seconds()
        days_until_expiry = max(0, (end - now.astimezone(VIENNA).date()).days)
        hours_until_expiry = round(seconds_left / 3600, 1)
        if seconds_left <= 0:
            status = "expired"
        elif seconds_left <= 14 * 24 * 3600:
            status = "expiring_soon"
        else:
            status = "healthy"

    return {
        "status": status,
        "valid_from": installed.get("valid_from"),
        "valid_until": end.isoformat() if end else None,
        "days_until_expiry": days_until_expiry,
        "hours_until_expiry": hours_until_expiry,
        "last_imported_at": installed.get("imported_at"),
        "last_checked_at": state.get("last_checked_at"),
        "last_check_result": state.get("last_result"),
        "last_check_failed_at": state.get("last_error_at"),
        "check_interval_hours": int(_check_interval(end, now).total_seconds() // 3600),
    }


@router.get("/api/timetable/status")
def get_timetable_status() -> dict:
    return timetable_status()
