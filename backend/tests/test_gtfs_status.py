"""Read-only GTFS status tests."""

import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone

from app.gtfs.importer import create_schema
from app.gtfs.status import timetable_status
from app.gtfs.updater import _write_feed_version


def make_db(path, valid_until=date(2026, 12, 12)):
    with closing(sqlite3.connect(path)) as connection:
        create_schema(connection)
        connection.execute(
            "INSERT INTO calendar VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("weekday", 1, 1, 1, 1, 1, 1, 1, "20251214", valid_until.strftime("%Y%m%d")),
        )
        connection.commit()
    _write_feed_version(path, "sha", {}, date(2025, 12, 14), valid_until)


def test_missing_database_is_unavailable(tmp_path):
    result = timetable_status(tmp_path / "absent.db", now=datetime(2026, 12, 8, tzinfo=timezone.utc))
    assert result["status"] == "unavailable"
    assert result["valid_until"] is None


def test_soon_to_expire(tmp_path):
    db = tmp_path / "metro.db"
    make_db(db)
    result = timetable_status(db, now=datetime(2026, 12, 8, tzinfo=timezone.utc))
    assert result["status"] == "expiring_soon"
    assert result["days_until_expiry"] == 4
    assert result["check_interval_hours"] == 3


def test_final_day_is_not_expired(tmp_path):
    db = tmp_path / "metro.db"
    make_db(db)
    result = timetable_status(db, now=datetime(2026, 12, 12, 11, tzinfo=timezone.utc))
    assert result["status"] == "expiring_soon"
    assert result["check_interval_hours"] == 1


def test_after_expiry(tmp_path):
    db = tmp_path / "metro.db"
    make_db(db)
    result = timetable_status(db, now=datetime(2026, 12, 13, 1, tzinfo=timezone.utc))
    assert result["status"] == "expired"
    assert result["check_interval_hours"] == 1


def test_far_from_expiry(tmp_path):
    db = tmp_path / "metro.db"
    make_db(db, valid_until=date(2027, 12, 12))
    result = timetable_status(db, now=datetime(2026, 12, 8, tzinfo=timezone.utc))
    assert result["status"] == "healthy"
    assert result["check_interval_hours"] == 3
