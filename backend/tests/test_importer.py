"""Tests for the GTFS ZIP -> SQLite import pipeline."""

import sqlite3
from contextlib import closing
from zipfile import ZipFile

import pytest

from app.gtfs import importer


class FakeConnection:
    """Record submitted batches without opening a database."""

    def __init__(self):
        self.batches = []

    def executemany(self, query, rows):
        self.batches.append(list(rows))


@pytest.mark.parametrize(
    "rows, expected",
    [
        ([], []),
        ([(1,), (2,)], [[(1,), (2,)]]),
        (
            [(1,), (2,), (3,), (4,), (5,), (6,)],
            [[(1,), (2,), (3,)], [(4,), (5,), (6,)]],
        ),
        (
            [(1,), (2,), (3,), (4,), (5,), (6,), (7,)],
            [[(1,), (2,), (3,)], [(4,), (5,), (6,)], [(7,)]],
        ),
    ],
)
def test_insert_batches(monkeypatch, rows, expected):
    monkeypatch.setattr(importer, "BATCH_SIZE", 3)
    connection = FakeConnection()

    importer.insert_batches(connection, "INSERT TEST", iter(rows))

    assert connection.batches == expected


def test_read_rows_handles_bom_and_quoted_commas(tmp_path):
    archive_path = tmp_path / "sample.zip"
    with ZipFile(archive_path, "w") as archive:
        archive.writestr(
            "stops.txt",
            '\ufeffstop_id,stop_name\ns1,"Station, A"\ns2,Station B\n',
        )

    with ZipFile(archive_path) as archive:
        rows = list(importer.read_rows(archive, "stops.txt"))

    assert rows == [
        {"stop_id": "s1", "stop_name": "Station, A"},
        {"stop_id": "s2", "stop_name": "Station B"},
    ]


def test_create_schema_has_required_tables_and_columns():
    with closing(sqlite3.connect(":memory:")) as connection:
        importer.create_schema(connection)
        names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        columns = connection.execute("PRAGMA table_info(routes)").fetchall()

    assert names == {
        "routes", "trips", "stops", "stop_times", "calendar", "calendar_dates"
    }
    assert [(row[1], row[2]) for row in columns] == [
        ("route_id", "TEXT"), ("line", "TEXT"), ("color", "TEXT")
    ]


def test_routes_primary_key_is_enforced():
    with closing(sqlite3.connect(":memory:")) as connection:
        importer.create_schema(connection)
        connection.execute(
            "INSERT INTO routes VALUES (?, ?, ?)", ("r1", "U1", "E3000F")
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO routes VALUES (?, ?, ?)", ("r1", "U2", "A862A4")
            )


def test_routes_line_is_required():
    with closing(sqlite3.connect(":memory:")) as connection:
        importer.create_schema(connection)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO routes VALUES (?, ?, ?)", ("r1", None, "E3000F")
            )


def test_create_indexes():
    with closing(sqlite3.connect(":memory:")) as connection:
        importer.create_schema(connection)
        importer.create_indexes(connection)
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }

    assert {
        "idx_trips_route", "idx_trips_service",
        "idx_stop_times_stop", "idx_calendar_dates",
    } <= indexes


@pytest.fixture
def gtfs_zip(tmp_path):
    """Minimal GTFS input with two metro routes and one bus route."""
    path = tmp_path / "sample_gtfs.zip"
    files = {
        "routes.txt": (
            "route_id,route_short_name,route_color\n"
            "r1,U1,E3000F\n"
            "r2,U2,A862A4\n"
            "bus1,10,FFFFFF\n"
        ),
        "trips.txt": (
            "route_id,service_id,trip_id,trip_headsign,direction_id\n"
            "r1,weekday,t1,Station B,0\n"
            "r2,weekday,t2,Station C,1\n"
            "bus1,bus_service,b1,Bus Terminal,0\n"
        ),
        "stops.txt": (
            "stop_id,stop_name\n"
            "s1,Station A\n"
            "s2,Station B\n"
            "s3,Station C\n"
        ),
        "stop_times.txt": (
            "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
            "t1,s1,1,08:00:00,08:00:00\n"
            "t1,s2,2,08:05:00,08:05:00\n"
            "t2,s2,1,09:00:00,09:00:00\n"
            "t2,s3,2,09:05:00,09:05:00\n"
            "b1,s1,1,10:00:00,10:00:00\n"
        ),
        "calendar.txt": (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            "weekday,1,1,1,1,1,0,0,20260101,20261231\n"
            "bus_service,1,1,1,1,1,0,0,20260101,20261231\n"
        ),
        "calendar_dates.txt": (
            "service_id,date,exception_type\n"
            "weekday,20261225,2\n"
            "bus_service,20261225,1\n"
        ),
    }
    with ZipFile(path, "w") as archive:
        for name, contents in files.items():
            archive.writestr(name, contents)
    return path


def test_import_gtfs_filters_non_metro_data(gtfs_zip, tmp_path):
    db_path = tmp_path / "output" / "metro.db"

    importer.import_gtfs(gtfs_zip, db_path)

    assert db_path.is_file()
    with closing(sqlite3.connect(db_path)) as connection:
        routes = connection.execute(
            "SELECT route_id, line, color FROM routes ORDER BY route_id"
        ).fetchall()
        trips = connection.execute(
            "SELECT trip_id, route_id, service_id FROM trips ORDER BY trip_id"
        ).fetchall()
        stop_times = connection.execute(
            "SELECT trip_id, stop_id, sequence FROM stop_times "
            "ORDER BY trip_id, sequence"
        ).fetchall()
        services = connection.execute(
            "SELECT service_id FROM calendar"
        ).fetchall()
        exceptions = connection.execute(
            "SELECT service_id, date, exception_type FROM calendar_dates"
        ).fetchall()
        stops = connection.execute(
            "SELECT stop_id, name FROM stops ORDER BY stop_id"
        ).fetchall()

    assert routes == [("r1", "U1", "E3000F"), ("r2", "U2", "A862A4")]
    assert trips == [("t1", "r1", "weekday"), ("t2", "r2", "weekday")]
    assert stop_times == [
        ("t1", "s1", 1), ("t1", "s2", 2),
        ("t2", "s2", 1), ("t2", "s3", 2),
    ]
    assert services == [("weekday",)]
    assert exceptions == [("weekday", "20261225", 2)]
    # The importer intentionally imports all stops, even though it filters trips.
    assert stops == [("s1", "Station A"), ("s2", "Station B"), ("s3", "Station C")]


def test_import_gtfs_preserves_existing_database_on_failure(gtfs_zip, tmp_path):
    db_path = tmp_path / "metro.db"
    db_path.write_bytes(b"existing timetable sentinel")
    before = db_path.read_bytes()

    # A required GTFS file is absent.
    bad_zip = tmp_path / "bad_gtfs.zip"
    with ZipFile(gtfs_zip) as source, ZipFile(bad_zip, "w") as destination:
        for name in source.namelist():
            if name != "calendar.txt":
                destination.writestr(name, source.read(name))

    with pytest.raises(KeyError):
        importer.import_gtfs(bad_zip, db_path)

    assert db_path.read_bytes() == before
    assert set(tmp_path.glob("*.db")) == {db_path}


def test_import_gtfs_replaces_existing_database_on_success(gtfs_zip, tmp_path):
    db_path = tmp_path / "metro.db"
    db_path.write_bytes(b"old version")

    importer.import_gtfs(gtfs_zip, db_path)

    with closing(sqlite3.connect(db_path)) as connection:
        count = connection.execute("SELECT COUNT(*) FROM trips").fetchone()[0]
    assert count == 2
    assert set(tmp_path.glob("*.db")) == {db_path}
