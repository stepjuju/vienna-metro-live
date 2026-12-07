
import sqlite3
from contextlib import closing
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app import main
from app.gtfs.importer import create_schema
from app.gtfs.schedule import (
    get_active_services,
    get_active_trains,
    get_supported_date_range,
    get_trains_at_time,
    get_trip_stops,
    get_trips_for_date,
)
from app.simulation.position import get_train_segment


@pytest.fixture
def test_db(tmp_path, monkeypatch):
    db_path = tmp_path / "test_metro.db"

    with closing(sqlite3.connect(db_path)) as connection:
        create_schema(connection)

        connection.execute(
            "INSERT INTO routes VALUES (?, ?, ?)",
            ("r1", "U1", "E3000F"),
        )

        connection.executemany(
            "INSERT INTO stops VALUES (?, ?)",
            [
                ("s1", "Station A"),
                ("s2", "Station B"),
            ],
        )

        connection.executemany(
            "INSERT INTO calendar VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "friday", 0, 0, 0, 0, 1, 0, 0,
                    "20261113", "20261114",
                ),
                (
                    "saturday", 0, 0, 0, 0, 0, 1, 0,
                    "20261113", "20261114",
                ),
            ],
        )

        connection.executemany(
            "INSERT INTO trips VALUES (?, ?, ?, ?, ?)",
            [
                ("overnight", "r1", "friday", "Station B", "0"),
                ("morning", "r1", "saturday", "Station B", "0"),
            ],
        )

        connection.executemany(
            "INSERT INTO stop_times VALUES (?, ?, ?, ?, ?)",
            [
                ("overnight", "s1", 1, "24:10:00", "24:10:00"),
                ("overnight", "s2", 2, "24:50:00", "24:50:00"),
                ("morning", "s1", 1, "00:20:00", "00:20:00"),
                ("morning", "s2", 2, "00:40:00", "00:40:00"),
            ],
        )
        connection.commit()

    monkeypatch.setattr(main, "DB_PATH", db_path)
    return db_path


@pytest.fixture
def db_connection(test_db):
    """Provide an isolated SQLite connection and close it after testing."""
    connection = sqlite3.connect(test_db)
    connection.row_factory = sqlite3.Row

    try:
        yield connection
    finally:
        connection.rollback()
        connection.close()


def test_midnight_includes_both_service_days(test_db):
    with closing(sqlite3.connect(test_db)) as connection:
        connection.row_factory = sqlite3.Row

        trains = get_trains_at_time(
            connection,
            date(2026, 11, 14),
            "00:30:00",
            "U1",
        )

    assert len(trains) == 2

    by_id = {train["trip_id"]: train for train in trains}

    assert by_id["overnight"]["service_date"] == "2026-11-13"
    assert by_id["morning"]["service_date"] == "2026-11-14"

    assert by_id["overnight"]["progress"] == pytest.approx(0.5)
    assert by_id["morning"]["progress"] == pytest.approx(0.5)


def test_calendar_exception_cancels_service(test_db):
    with closing(sqlite3.connect(test_db)) as connection:
        connection.row_factory = sqlite3.Row

        connection.execute(
            "INSERT INTO calendar_dates VALUES (?, ?, ?)",
            ("friday", "20261113", 2),
        )
        connection.commit()

        services = get_active_services(
            connection,
            date(2026, 11, 13),
        )

    assert "friday" not in services


def test_interpolation():
    stops = [
        {
            "stop_id": "s1",
            "station": "Station A",
            "arrival": "04:59:00",
            "departure": "04:59:00",
        },
        {
            "stop_id": "s2",
            "station": "Station B",
            "arrival": "05:01:00",
            "departure": "05:01:00",
        },
    ]

    result = get_train_segment(stops, "05:00:00")

    assert result["status"] == "moving"
    assert result["progress"] == pytest.approx(0.5)
    assert result["departure"] == "04:59:00"
    assert result["arrival"] == "05:01:00"
    assert result["from_stop_id"] == "s1"
    assert result["to_stop_id"] == "s2"


def test_api_returns_overnight_trains(test_db, monkeypatch):
    class FakeStationRegistry:
        def resolve(self, stop_id: str) -> str:
            mapping = {
                "s1": "test-station-1",
                "s2": "test-station-2",
            }
            return mapping[stop_id]

    monkeypatch.setattr(
        main,
        "get_station_registry",
        lambda: FakeStationRegistry(),
    )
    client = TestClient(main.app)

    response = client.get(
        "/api/trains",
        params={
            "line": "U1",
            "date": "2026-11-14",
            "time": "00:30:00",
        },
    )

    assert response.status_code == 200

    data = response.json()
    assert data["count"] == 2


@pytest.mark.parametrize(
    "params",
    [
        {
            "line": "U5",
            "date": "2026-11-14",
            "time": "00:30:00",
        },
        {
            "line": "U1",
            "date": "2030-01-01",
            "time": "00:30:00",
        },
        {
            "line": "U1",
            "date": "2026-11-14",
            "time": "25:00:00",
        },
    ],
)
def test_api_rejects_invalid_requests(test_db, params):
    client = TestClient(main.app)

    response = client.get("/api/trains", params=params)

    assert response.status_code == 422

# ---------------------------------------------------------
# Calendar and service availability
# ---------------------------------------------------------

def test_calendar_exception_adds_service(db_connection):
    """An exception of type 1 activates an otherwise inactive service."""
    db_connection.execute(
        "INSERT INTO calendar_dates VALUES (?, ?, ?)",
        ("friday", "20261114", 1),
    )

    services = get_active_services(
        db_connection,
        date(2026, 11, 14),
    )

    assert "friday" in services
    assert "saturday" in services


def test_services_inactive_outside_calendar(db_connection):
    """Services must not run outside their configured date range."""
    services = get_active_services(
        db_connection,
        date(2026, 11, 15),
    )

    assert services == set()


def test_no_trips_when_no_active_services(db_connection):
    """If no service operates, no trips should be returned."""
    trips = get_trips_for_date(
        db_connection,
        date(2026, 11, 15),
        "U1",
    )

    assert trips == []


# ---------------------------------------------------------
# Trip filtering and stop ordering
# ---------------------------------------------------------

def test_get_trips_for_date(db_connection):
    """Only trips active on the requested date are selected."""
    trips = get_trips_for_date(
        db_connection,
        date(2026, 11, 13),
        "U1",
    )

    assert [trip["trip_id"] for trip in trips] == [
        "overnight"
    ]


def test_get_trips_filters_by_line(db_connection):
    """U1 trips must not be returned for another line."""
    trips = get_trips_for_date(
        db_connection,
        date(2026, 11, 13),
        "U2",
    )

    assert trips == []


def test_trip_stops_are_ordered(db_connection):
    """Stop sequence, not insertion order, determines route order."""
    db_connection.execute(
        "INSERT INTO stop_times VALUES (?, ?, ?, ?, ?)",
        ("overnight", "s1", 3, "25:00:00", "25:00:00"),
    )

    stops = get_trip_stops(
        db_connection,
        "overnight",
    )

    assert [stop["sequence"] for stop in stops] == [
        1, 2, 3
    ]
    assert [stop["stop_id"] for stop in stops] == [
        "s1", "s2", "s1"
    ]


def test_unknown_trip_has_no_stops(db_connection):
    """Unknown trip IDs should return an empty result."""
    stops = get_trip_stops(
        db_connection,
        "nonexistent-trip",
    )

    assert stops == []


# ---------------------------------------------------------
# Active trains
# ---------------------------------------------------------

def test_active_trains_for_service_date(db_connection):
    """Only the Friday trip is active at Friday 24:30."""
    trains = get_active_trains(
        db_connection,
        date(2026, 11, 13),
        "24:30:00",
        "U1",
    )

    assert len(trains) == 1
    assert trains[0]["trip_id"] == "overnight"
    assert trains[0]["status"] == "moving"
    assert trains[0]["progress"] == pytest.approx(0.5)


def test_no_active_trains_without_service(db_connection):
    """A date without scheduled services has no active trains."""
    trains = get_active_trains(
        db_connection,
        date(2026, 11, 15),
        "12:00:00",
        "U1",
    )

    assert trains == []


# ---------------------------------------------------------
# Supported dates and error handling
# ---------------------------------------------------------

def test_supported_date_range(db_connection):
    """Calendar boundaries define the available timetable."""
    first_date, last_date = get_supported_date_range(
        db_connection
    )

    assert first_date == date(2026, 11, 13)
    assert last_date == date(2026, 11, 14)


def test_supported_date_range_without_calendar(db_connection):
    """An empty GTFS database must produce a clear error."""
    db_connection.execute("DELETE FROM calendar")
    db_connection.execute("DELETE FROM calendar_dates")

    with pytest.raises(
        ValueError,
        match="No GTFS timetable is available",
    ):
        get_supported_date_range(db_connection)


@pytest.mark.parametrize(
    "target_date, current_time",
    [
        (date(2026, 11, 12), "12:00:00"),
        (date(2026, 11, 15), "12:00:00"),
        (date(2026, 11, 14), "24:00:00"),
    ],
)
def test_trains_at_time_rejects_out_of_range(
    db_connection, target_date, current_time
):
    """Requests outside supported dates or clock times must fail."""
    with pytest.raises(ValueError):
        get_trains_at_time(
            db_connection,
            target_date,
            current_time,
            "U1",
        )

# ---------------------------------------------------------
# FastAPI endpoint tests
# ---------------------------------------------------------


def test_health_endpoint():
    """The health endpoint must be reachable."""
    client = TestClient(main.app)

    response = client.get("/health")

    assert response.status_code == 200
    assert isinstance(response.json(), dict)


def test_api_returns_train_positions(test_db, monkeypatch):
    """The API must return the two scheduled trains."""

    class FakeStationRegistry:
        def resolve(self, stop_id):
            return {
                "s1": "test-station-1",
                "s2": "test-station-2",
            }[stop_id]

    monkeypatch.setattr(
        main,
        "get_station_registry",
        lambda: FakeStationRegistry(),
    )

    client = TestClient(main.app)

    response = client.get(
        "/api/trains",
        params={
            "line": "U1",
            "date": "2026-11-14",
            "time": "00:30:00",
        },
    )

    assert response.status_code == 200

    data = response.json()

    assert data["count"] == 2
    assert len(data["trains"]) == 2


def test_api_returns_canonical_station_ids(test_db, monkeypatch):
    """Moving trains must contain IDs understood by the frontend."""

    class FakeStationRegistry:
        def resolve(self, stop_id):
            return {
                "s1": "test-station-1",
                "s2": "test-station-2",
            }[stop_id]

    monkeypatch.setattr(
        main,
        "get_station_registry",
        lambda: FakeStationRegistry(),
    )

    client = TestClient(main.app)

    response = client.get(
        "/api/trains",
        params={
            "line": "U1",
            "date": "2026-11-14",
            "time": "00:30:00",
        },
    )

    assert response.status_code == 200

    trains = response.json()["trains"]

    for train in trains:
        assert train["status"] == "moving"
        assert train["from_station_id"] == "test-station-1"
        assert train["to_station_id"] == "test-station-2"
        assert train["progress"] == pytest.approx(0.5)


@pytest.mark.parametrize(
    "params",
    [
        {
            "line": "U5",
            "date": "2026-11-14",
            "time": "00:30:00",
        },
        {
            "line": "U1",
            "date": "2030-01-01",
            "time": "00:30:00",
        },
        {
            "line": "U1",
            "date": "2026-11-14",
            "time": "25:00:00",
        },
    ],
)
def test_api_invalid_parameters(test_db, params):
    """Invalid query parameters must produce validation errors."""
    client = TestClient(main.app)

    response = client.get("/api/trains", params=params)

    assert response.status_code == 422
    assert "detail" in response.json()


def test_api_returns_lines(test_db):
    """The API returns lines stored in the GTFS database."""
    client = TestClient(main.app)

    response = client.get("/api/lines")

    assert response.status_code == 200
    assert response.json() == [
        {"line": "U1", "color": "#E3000F"}
    ]


def test_api_returns_503_when_station_mapping_fails(
    test_db, monkeypatch
):
    """A missing station mapping must return HTTP 503."""

    class BrokenStationRegistry:
        def resolve(self, stop_id):
            raise KeyError(stop_id)

    monkeypatch.setattr(
        main,
        "get_station_registry",
        lambda: BrokenStationRegistry(),
    )

    client = TestClient(main.app)

    response = client.get(
        "/api/trains",
        params={
            "line": "U1",
            "date": "2026-11-14",
            "time": "00:30:00",
        },
    )

    assert response.status_code == 503
    assert response.json()["detail"] == (
        "Station mapping is unavailable or incomplete."
    )


def test_live_endpoint(monkeypatch):
    """Live endpoint returns the expected response structure."""

    def fake_query_trains(line, target_date, current_time):
        return {
            "line": line,
            "date": target_date.isoformat(),
            "time": current_time,
            "count": 0,
            "trains": [],
        }

    monkeypatch.setattr(
        main,
        "query_trains",
        fake_query_trains,
    )

    client = TestClient(main.app)

    response = client.get(
        "/api/trains/live",
        params={"line": "U1"},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["mode"] == "live"
    assert data["line"] == "U1"
    assert data["count"] == 0
    assert data["trains"] == []
