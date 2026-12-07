
"""Tests for timetable-based train position estimation."""

import pytest

from app.simulation.position import (
    get_train_segment,
    interpolate_position,
    time_to_seconds,
)

# ---------------------------------------------------------
# Fixtures: reusable, predictable test data
# ---------------------------------------------------------

@pytest.fixture
def three_stop_trip():
    """A -> B -> C, including a one-minute stop at B."""
    return [
        {
            "station": "Station A",
            "stop_id": "stop-a",
            "arrival": "10:00:00",
            "departure": "10:00:00",
        },
        {
            "station": "Station B",
            "stop_id": "stop-b",
            "arrival": "10:02:00",
            "departure": "10:03:00",
        },
        {
            "station": "Station C",
            "stop_id": "stop-c",
            "arrival": "10:05:00",
            "departure": "10:05:00",
        },
    ]


# ---------------------------------------------------------
# 1. Coordinate interpolation
# ---------------------------------------------------------

@pytest.mark.parametrize(
    "start, end, departure, arrival, current, expected",
    [
        ((0, 0), (120, 60), 0, 120, 60, (60, 30)),
        ((0, 0), (120, 0), 20, 140, 0, (0, 0)),
        ((0, 0), (120, 0), 20, 140, 200, (120, 0)),
        ((0, 0), (120, 0), 20, 140, 20, (0, 0)),
        ((0, 0), (120, 0), 20, 140, 140, (120, 0)),
        ((100, 50), (0, -50), 0, 100, 25, (75, 25)),
        ((10, 10), (10, 10), 0, 100, 50, (10, 10)),
    ],
)
def test_interpolate_position(
    start, end, departure, arrival, current, expected
):
    """Interpolation must work in both directions and clamp boundaries."""
    result = interpolate_position(
        start, end, departure, arrival, current
    )
    assert result == pytest.approx(expected)


@pytest.mark.parametrize(
    "departure, arrival",
    [
        (10, 10),
        (20, 10),
    ],
)
def test_interpolation_rejects_invalid_interval(
    departure, arrival
):
    """Zero-length and negative-length intervals are invalid."""
    with pytest.raises(
        ValueError,
        match="arrival_seconds must be after departure_seconds",
    ):
        interpolate_position(
            (0, 0), (100, 0), departure, arrival, 10
        )


# ---------------------------------------------------------
# 2. GTFS time conversion
# ---------------------------------------------------------

@pytest.mark.parametrize(
    "value, expected",
    [
        ("00:00:00", 0),
        ("00:00:01", 1),
        ("01:00:00", 3600),
        ("12:30:45", 45045),
        ("23:59:59", 86399),
        ("24:00:00", 86400),
        ("25:15:00", 90900),
    ],
)
def test_time_to_seconds(value, expected):
    """GTFS supports service-day times beyond 24:00:00."""
    assert time_to_seconds(value) == expected


# ---------------------------------------------------------
# 3. Train segment selection
# ---------------------------------------------------------

@pytest.mark.parametrize(
    "current_time",
    [
        "09:59:59",
        "10:05:01",
    ],
)
def test_train_inactive_outside_trip(
    three_stop_trip, current_time
):
    """A train must not appear before its trip or after its arrival."""
    assert get_train_segment(
        three_stop_trip, current_time
    ) is None


def test_empty_trip_returns_none():
    """An empty stop sequence cannot produce a position."""
    assert get_train_segment([], "10:00:00") is None


@pytest.mark.parametrize(
    "current_time, from_id, to_id, expected_progress",
    [
        ("10:00:00", "stop-a", "stop-b", 0.0),
        ("10:01:00", "stop-a", "stop-b", 0.5),
        ("10:03:00", "stop-b", "stop-c", 0.0),
        ("10:04:00", "stop-b", "stop-c", 0.5),
    ],
)
def test_train_moving(
    three_stop_trip,
    current_time,
    from_id,
    to_id,
    expected_progress,
):
    """Moving trains must identify both stops and correct progress."""
    result = get_train_segment(
        three_stop_trip, current_time
    )

    assert result is not None
    assert result["status"] == "moving"
    assert result["from_stop_id"] == from_id
    assert result["to_stop_id"] == to_id
    assert result["progress"] == pytest.approx(
        expected_progress
    )


@pytest.mark.parametrize(
    "current_time",
    [
        "10:02:00",
        "10:02:30",
        "10:02:59",
    ],
)
def test_train_waiting_at_intermediate_station(
    three_stop_trip, current_time
):
    """A train must remain at B during its scheduled dwell time."""
    result = get_train_segment(
        three_stop_trip, current_time
    )

    assert result is not None
    assert result["status"] == "stopped"
    assert result["station"] == "Station B"
    assert result["stop_id"] == "stop-b"
    assert result["arrival"] == "10:02:00"
    assert result["departure"] == "10:03:00"
    assert result["progress"] == 0.0


def test_train_at_final_station(three_stop_trip):
    """At the final arrival time, the train is stopped at C."""
    result = get_train_segment(
        three_stop_trip, "10:05:00"
    )

    assert result is not None
    assert result["status"] == "stopped"
    assert result["station"] == "Station C"
    assert result["stop_id"] == "stop-c"
    assert result["progress"] == 1.0


def test_train_waiting_at_first_station():
    """A train may have a dwell period before its first departure."""
    stops = [
        {
            "station": "Station A",
            "stop_id": "stop-a",
            "arrival": "10:00:00",
            "departure": "10:01:00",
        },
        {
            "station": "Station B",
            "stop_id": "stop-b",
            "arrival": "10:03:00",
            "departure": "10:03:00",
        },
    ]

    result = get_train_segment(stops, "10:00:30")

    assert result is not None
    assert result["status"] == "stopped"
    assert result["station"] == "Station A"
    assert result["stop_id"] == "stop-a"


def test_single_stop_trip():
    """A one-stop trip is present only at its recorded arrival."""
    stops = [
        {
            "station": "Station A",
            "stop_id": "stop-a",
            "arrival": "12:00:00",
            "departure": "12:00:00",
        }
    ]

    result = get_train_segment(stops, "12:00:00")

    assert result is not None
    assert result["status"] == "stopped"
    assert result["stop_id"] == "stop-a"
    assert result["progress"] == 1.0


def test_train_crosses_midnight():
    """GTFS times above 24:00 belong to the same service-day timeline."""
    stops = [
        {
            "station": "Station A",
            "stop_id": "stop-a",
            "arrival": "23:58:00",
            "departure": "23:58:00",
        },
        {
            "station": "Station B",
            "stop_id": "stop-b",
            "arrival": "24:02:00",
            "departure": "24:02:00",
        },
    ]

    result = get_train_segment(stops, "24:00:00")

    assert result is not None
    assert result["status"] == "moving"
    assert result["progress"] == pytest.approx(0.5)


def test_train_preserves_gtfs_stop_ids(three_stop_trip):
    """Downstream station enrichment requires original GTFS IDs."""
    result = get_train_segment(
        three_stop_trip, "10:01:00"
    )

    assert result is not None
    assert result["from_stop_id"] == "stop-a"
    assert result["to_stop_id"] == "stop-b"
    assert result["from"] == "Station A"
    assert result["to"] == "Station B"
