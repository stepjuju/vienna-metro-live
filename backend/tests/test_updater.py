"""Offline tests: no network requests and no writes to the real metro.db."""

import csv
import io
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import pytest

from app.core.config import FEED_URL
from app.gtfs import updater
from app.gtfs.importer import create_schema


def make_gtfs_zip(path, *, include_calendar=True, lines=("U1", "U2", "U3", "U4", "U6")):
    def csv_bytes(headers, records):
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerows(records)
        return output.getvalue().encode("utf-8")

    routes = [(f"r{i}", line, "E3000F") for i, line in enumerate(lines)]
    trips = [(f"t{i}", f"r{i}", "weekday", "Station B", "0") for i in range(len(routes))]
    stop_times = [
        (f"t{i}", "s1", "1", "10:00:00", "10:00:00") for i in range(len(trips))
    ] + [
        (f"t{i}", "s2", "2", "10:05:00", "10:05:00") for i in range(len(trips))
    ]
    files = {
        "routes.txt": csv_bytes(["route_id", "route_short_name", "route_color"], routes),
        "trips.txt": csv_bytes(["trip_id", "route_id", "service_id", "trip_headsign", "direction_id"], trips),
        "stops.txt": csv_bytes(["stop_id", "stop_name"], [("s1", "Station A"), ("s2", "Station B")]),
        "stop_times.txt": csv_bytes(["trip_id", "stop_id", "stop_sequence", "arrival_time", "departure_time"], stop_times),
        "calendar_dates.txt": csv_bytes(["service_id", "date", "exception_type"], []),
    }
    if include_calendar:
        files["calendar.txt"] = csv_bytes(
            ["service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "start_date", "end_date"],
            [("weekday", 1, 1, 1, 1, 1, 0, 0, "20261201", "20271231")],
        )
    with ZipFile(path, "w") as archive:
        for name, contents in files.items():
            archive.writestr(name, contents)


def fake_fetch_from_archive(monkeypatch, archive_path, fingerprint="new-sha"):
    def fetch(destination, etag, modified):
        destination.write_bytes(archive_path.read_bytes())
        return True, {"etag": '"version-2"', "last_modified": None}, fingerprint
    monkeypatch.setattr(updater, "_download", fetch)


def create_existing_db(path):
    with closing(sqlite3.connect(path)) as connection:
        create_schema(connection)
        connection.execute(
            "INSERT INTO calendar VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("old", 1, 1, 1, 1, 1, 1, 1, "20251201", "20261212"),
        )
        connection.commit()


def create_mapping(path, stops=None, schema_version=1):
    path.write_text(
        json.dumps({"schema_version": schema_version, "stops": stops if stops is not None else {"s1": "vie-a", "s2": "vie-b"}}),
        encoding="utf-8",
    )
    path.with_name("stations.json").write_text(
        json.dumps({"schema_version": 1, "stations": [{"id": "vie-a"}, {"id": "vie-b"}]}),
        encoding="utf-8",
    )
    return path


def set_installed_version(database, sha="old", etag='"version-1"', end=date(2026, 12, 12)):
    updater._write_feed_version(
        database,
        sha,
        {"etag": etag, "last_modified": None},
        date(2025, 12, 14),
        end,
    )


def save_check_state(database, when):
    database.with_suffix(".gtfs-state.json").write_text(
        json.dumps({"last_checked_at": when.isoformat()}), encoding="utf-8"
    )


def test_first_download_imports_valid_feed(tmp_path, monkeypatch):
    archive = tmp_path / "feed.zip"
    make_gtfs_zip(archive)
    fake_fetch_from_archive(monkeypatch, archive)
    mapping = create_mapping(tmp_path / "mapping.json")
    database = tmp_path / "metro.db"

    assert updater.check_for_update(database, mapping_path=mapping) == "updated"
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM routes").fetchone()[0] == 5
        assert connection.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 5
    version = updater._read_feed_version(database)
    assert version["valid_until"] == "2027-12-31"
    assert version["sha256"] == "new-sha"
    assert version["source"] == FEED_URL
    state = updater._read_metadata(database.with_suffix(".gtfs-state.json"))
    assert state["last_result"] == "updated"
    assert state["last_checked_at"]


def test_unchanged_response_keeps_database(tmp_path, monkeypatch):
    database = tmp_path / "metro.db"
    create_existing_db(database)
    set_installed_version(database)
    before = database.read_bytes()

    def no_change(destination, etag, modified):
        assert etag == '"version-1"'
        return False, {}, None

    monkeypatch.setattr(updater, "_download", no_change)
    assert updater.check_for_update(database) == "unchanged"
    assert database.read_bytes() == before


def test_missing_database_forces_download_despite_saved_etag(tmp_path, monkeypatch):
    database = tmp_path / "metro.db"
    database.with_suffix(".gtfs-state.json").write_text(
        json.dumps({"etag": '"version-1"', "last_checked_at": datetime.now(timezone.utc).isoformat()}),
        encoding="utf-8",
    )
    archive = tmp_path / "feed.zip"
    make_gtfs_zip(archive)
    mapping = create_mapping(tmp_path / "mapping.json")

    def fetch(destination, etag, modified):
        assert etag is None
        assert modified is None
        destination.write_bytes(archive.read_bytes())
        return True, {}, "changed"

    monkeypatch.setattr(updater, "_download", fetch)
    assert updater.check_for_update(database, mapping_path=mapping, respect_schedule=True) == "updated"
    assert database.is_file()


def test_bad_feed_preserves_old_database_and_metadata(tmp_path, monkeypatch):
    database = tmp_path / "metro.db"
    create_existing_db(database)
    set_installed_version(database)
    version_before = database.read_bytes()
    archive = tmp_path / "broken.zip"
    make_gtfs_zip(archive, include_calendar=False)
    fake_fetch_from_archive(monkeypatch, archive)
    mapping = create_mapping(tmp_path / "mapping.json")

    with pytest.raises(KeyError):
        updater.check_for_update(database, mapping_path=mapping)
    assert database.read_bytes() == version_before
    assert updater._read_metadata(database.with_suffix(".gtfs-state.json"))["last_error"]


def test_rejects_unmapped_stops(tmp_path, monkeypatch):
    database = tmp_path / "metro.db"
    create_existing_db(database)
    before = database.read_bytes()
    archive = tmp_path / "feed.zip"
    make_gtfs_zip(archive)
    fake_fetch_from_archive(monkeypatch, archive)
    mapping = create_mapping(tmp_path / "mapping.json", stops={"s1": "vie-a"})

    with pytest.raises(updater.InvalidFeedError, match="Unmapped GTFS stop IDs"):
        updater.check_for_update(database, mapping_path=mapping)
    assert database.read_bytes() == before


def test_same_hash_skips_import(tmp_path, monkeypatch):
    database = tmp_path / "metro.db"
    create_existing_db(database)
    set_installed_version(database, sha="same")
    before = database.read_bytes()
    archive = tmp_path / "feed.zip"
    make_gtfs_zip(archive)
    fake_fetch_from_archive(monkeypatch, archive, fingerprint="same")

    assert updater.check_for_update(database) == "unchanged"
    assert database.read_bytes() == before


def test_rejects_unsupported_mapping_schema(tmp_path, monkeypatch):
    database = tmp_path / "metro.db"
    create_existing_db(database)
    before = database.read_bytes()
    archive = tmp_path / "feed.zip"
    make_gtfs_zip(archive)
    fake_fetch_from_archive(monkeypatch, archive)
    mapping = create_mapping(tmp_path / "mapping.json", schema_version=99)
    with pytest.raises(updater.InvalidFeedError, match="Unsupported station mapping schema"):
        updater.check_for_update(database, mapping_path=mapping)
    assert database.read_bytes() == before


def test_rejects_missing_stops_mapping(tmp_path, monkeypatch):
    database = tmp_path / "metro.db"
    create_existing_db(database)
    before = database.read_bytes()
    archive = tmp_path / "feed.zip"
    make_gtfs_zip(archive)
    fake_fetch_from_archive(monkeypatch, archive)
    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    with pytest.raises(updater.InvalidFeedError, match="must contain a 'stops' JSON object"):
        updater.check_for_update(database, mapping_path=mapping)
    assert database.read_bytes() == before


def test_wrong_feed_source_ignores_old_etag(tmp_path, monkeypatch):
    database = tmp_path / "metro.db"
    create_existing_db(database)
    set_installed_version(database)
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("UPDATE gtfs_metadata SET value=? WHERE key='source'", ("https://example.com/old-feed.zip",))
        connection.commit()
    archive = tmp_path / "feed.zip"
    make_gtfs_zip(archive)
    mapping = create_mapping(tmp_path / "mapping.json")

    def fetch(destination, etag, modified):
        assert etag is None
        assert modified is None
        destination.write_bytes(archive.read_bytes())
        return True, {}, "new-hash"

    monkeypatch.setattr(updater, "_download", fetch)
    assert updater.check_for_update(database, mapping_path=mapping) == "updated"


def test_rejects_missing_metro_line(tmp_path, monkeypatch):
    database = tmp_path / "metro.db"
    create_existing_db(database)
    before = database.read_bytes()
    archive = tmp_path / "feed.zip"
    make_gtfs_zip(archive, lines=("U1", "U2", "U3", "U4"))
    fake_fetch_from_archive(monkeypatch, archive)
    mapping = create_mapping(tmp_path / "mapping.json")
    with pytest.raises(updater.InvalidFeedError, match="Missing U-Bahn lines"):
        updater.check_for_update(database, mapping_path=mapping)
    assert database.read_bytes() == before


def test_scheduler_skips_when_recently_checked(tmp_path, monkeypatch):
    database = tmp_path / "metro.db"
    create_existing_db(database)
    set_installed_version(database, end=date(2027, 12, 31))
    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    save_check_state(database, now - timedelta(hours=2))
    def never_download(*args):
        pytest.fail("No network call expected when not due")
    monkeypatch.setattr(updater, "_download", never_download)
    assert updater.check_for_update(database, respect_schedule=True, now=now) == "skipped"


def test_scheduler_checks_after_three_hours(tmp_path, monkeypatch):
    database = tmp_path / "metro.db"
    create_existing_db(database)
    set_installed_version(database, end=date(2027, 12, 31))
    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    save_check_state(database, now - timedelta(hours=3))
    calls = []
    def fetch(*args):
        calls.append(args)
        return False, {}, None
    monkeypatch.setattr(updater, "_download", fetch)
    assert updater.check_for_update(database, respect_schedule=True, now=now) == "unchanged"
    assert len(calls) == 1
    assert updater._read_metadata(database.with_suffix(".gtfs-state.json"))["last_checked_at"] == now.isoformat()


def test_scheduler_hourly_near_expiry(tmp_path, monkeypatch):
    database = tmp_path / "metro.db"
    create_existing_db(database)
    set_installed_version(database, end=date(2026, 12, 8))
    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    save_check_state(database, now - timedelta(minutes=70))
    monkeypatch.setattr(updater, "_download", lambda *args: (False, {}, None))
    assert updater.check_for_update(database, respect_schedule=True, now=now) == "unchanged"


def test_scheduler_check_after_expiry_hourly():
    now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    assert updater._check_interval(date(2026, 12, 8), now) == timedelta(hours=1)


def test_uses_vienna_midnight_for_expiry():
    now = datetime(2026, 12, 8, 0, 30, tzinfo=ZoneInfo("Europe/Vienna"))
    assert updater._check_interval(date(2026, 12, 8), now) == timedelta(hours=1)


def test_bad_download_does_not_advance_last_checked(tmp_path, monkeypatch):
    database = tmp_path / "metro.db"
    create_existing_db(database)
    set_installed_version(database)
    old = datetime(2026, 12, 7, 11, tzinfo=timezone.utc)
    save_check_state(database, old)
    def fail(*args):
        raise OSError("temporary outage")
    monkeypatch.setattr(updater, "_download", fail)
    with pytest.raises(OSError, match="temporary outage"):
        updater.check_for_update(database, now=old + timedelta(hours=5))
    state = updater._read_metadata(database.with_suffix(".gtfs-state.json"))
    assert state["last_checked_at"] == old.isoformat()
    assert "temporary outage" in state["last_error"]


def test_lock_prevents_concurrent_updates(tmp_path):
    database = tmp_path / "metro.db"
    with (
        updater._update_lock(database),
        pytest.raises(updater.UpdateAlreadyRunning),
        updater._update_lock(database),
    ):
        pass


def test_rejects_unknown_canonical_station_id(tmp_path, monkeypatch):
    database = tmp_path / "metro.db"
    create_existing_db(database)
    before = database.read_bytes()
    archive = tmp_path / "feed.zip"
    make_gtfs_zip(archive)
    fake_fetch_from_archive(monkeypatch, archive)
    mapping = create_mapping(tmp_path / "mapping.json", stops={"s1": "vie-a", "s2": "vie-fake"})

    with pytest.raises(updater.InvalidFeedError, match="Unknown canonical station IDs"):
        updater.check_for_update(database, mapping_path=mapping)
    assert database.read_bytes() == before


def test_rejects_missing_canonical_manifest(tmp_path, monkeypatch):
    database = tmp_path / "metro.db"
    create_existing_db(database)
    before = database.read_bytes()
    archive = tmp_path / "feed.zip"
    make_gtfs_zip(archive)
    fake_fetch_from_archive(monkeypatch, archive)
    mapping = create_mapping(tmp_path / "mapping.json")
    mapping.with_name("stations.json").unlink()

    with pytest.raises(updater.InvalidFeedError, match="Canonical station registry is missing"):
        updater.check_for_update(database, mapping_path=mapping)
    assert database.read_bytes() == before
