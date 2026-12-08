"""Safely refresh Wiener Linien GTFS data.

Manual check (always contacts source): python -m app.gtfs.updater --force
Scheduled invocation (checks only when due): python -m app.gtfs.updater
Run the scheduled invocation hourly using Windows Task Scheduler / systemd timer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from app.core.config import DB_PATH, FEED_URL, GTFS_DOWNLOAD_TIMEOUT, STOP_MAPPING_PATH
from app.gtfs.importer import METRO_LINES, import_gtfs
from app.gtfs.schedule import get_supported_date_range

LOG = logging.getLogger(__name__)
VIENNA = ZoneInfo("Europe/Vienna")
NORMAL_INTERVAL = timedelta(hours=3)
URGENT_INTERVAL = timedelta(hours=1)


class InvalidFeedError(ValueError):
    """The downloaded GTFS data is not safe to activate."""


class UpdateAlreadyRunning(RuntimeError):
    """An updater process already holds the database update lock."""


def _read_metadata(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError):
        LOG.warning("Ignoring invalid updater state at %s", path)
        return {}


def _save_metadata(path: Path, data: dict) -> None:
    """Atomically store operational state (not authoritative feed identity)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".gtfs-state-", suffix=".json", dir=path.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2, sort_keys=True)
            file.write("\n")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _read_feed_version(db_path: Path) -> dict:
    """Read version data from the installed DB; missing table = legacy database."""
    if not db_path.is_file():
        return {}
    try:
        with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
            rows = connection.execute("SELECT key, value FROM gtfs_metadata").fetchall()
        return dict(rows)
    except sqlite3.Error:
        LOG.info("No readable GTFS version metadata in %s", db_path)
        return {}


def _write_feed_version(
    db_path: Path, fingerprint: str, headers: dict, start: date, end: date
) -> dict:
    """Save feed identity inside the candidate DB before activating it."""
    metadata = {
        "sha256": fingerprint,
        "source": FEED_URL,
        "etag": headers.get("etag") or "",
        "last_modified": headers.get("last_modified") or "",
        "valid_from": start.isoformat(),
        "valid_until": end.isoformat(),
        "imported_at": datetime.now(timezone.utc).isoformat(),
    }
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS gtfs_metadata "
            "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT OR REPLACE INTO gtfs_metadata (key, value) VALUES (?, ?)",
            metadata.items(),
        )
        connection.commit()
    return metadata


def _download(path: Path, etag: str | None, modified: str | None) -> tuple[bool, dict, str | None]:
    """Conditional GET; for HTTP 200 write ZIP and return its SHA-256."""
    headers = {"User-Agent": "vienna-metro-live/0.1"}
    if etag:
        headers["If-None-Match"] = etag
    if modified:
        headers["If-Modified-Since"] = modified
    request = Request(FEED_URL, headers=headers)
    try:
        response = urlopen(request, timeout=GTFS_DOWNLOAD_TIMEOUT)
    except HTTPError as exc:
        if exc.code == 304:
            exc.close()
            return False, {}, None
        raise

    sha = hashlib.sha256()
    with response:
        response_headers = {
            "etag": response.headers.get("ETag"),
            "last_modified": response.headers.get("Last-Modified"),
        }
        with path.open("wb") as destination:
            while block := response.read(1024 * 1024):
                sha.update(block)
                destination.write(block)
    return True, response_headers, sha.hexdigest()


def _load_canonical_station_ids(mapping_path: Path) -> set[str]:
    """Use the same canonical station registry as the FastAPI application."""
    path = mapping_path.with_name("stations.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InvalidFeedError(f"Canonical station registry is missing or invalid: {path}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise InvalidFeedError("Unsupported canonical station registry schema")
    stations = data.get("stations")
    if not isinstance(stations, list) or not stations:
        raise InvalidFeedError("Canonical station registry requires nonempty stations list")
    ids = []
    for station in stations:
        if not isinstance(station, dict) or not isinstance(station.get("id"), str) or not station["id"]:
            raise InvalidFeedError("Canonical station registry contains an invalid station")
        ids.append(station["id"])
    if len(ids) != len(set(ids)):
        raise InvalidFeedError("Canonical station registry has duplicate station IDs")
    return set(ids)


def _validate_candidate(candidate: Path, current: Path, mapping_path: Path) -> tuple[date, date]:
    """Check a candidate before replacing the active database."""
    with closing(sqlite3.connect(candidate)) as connection:
        connection.row_factory = sqlite3.Row
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise InvalidFeedError(f"SQLite integrity check failed: {integrity}")

        lines = {row[0] for row in connection.execute("SELECT DISTINCT line FROM routes")}
        if not METRO_LINES.issubset(lines):
            raise InvalidFeedError(f"Missing U-Bahn lines: {sorted(METRO_LINES - lines)}")

        for table in ("trips", "stop_times", "calendar"):
            count = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            if count == 0:
                raise InvalidFeedError(f"Empty required GTFS table: {table}")

        if not mapping_path.is_file():
            raise InvalidFeedError(f"Missing station mapping: {mapping_path}")
        try:
            mapping_data = json.loads(mapping_path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise InvalidFeedError("Station mapping is unreadable or invalid JSON") from exc
        if not isinstance(mapping_data, dict) or mapping_data.get("schema_version") != 1:
            raise InvalidFeedError("Unsupported station mapping schema version")
        mapping = mapping_data.get("stops")
        if not isinstance(mapping, dict):
            raise InvalidFeedError("Station mapping must contain a 'stops' JSON object")
        stops_used = {row[0] for row in connection.execute("SELECT DISTINCT stop_id FROM stop_times")}
        unmapped = stops_used - mapping.keys()
        if unmapped:
            raise InvalidFeedError(
                f"Unmapped GTFS stop IDs ({len(unmapped)}): {sorted(unmapped)[:10]}"
            )
        if any(not isinstance(mapping[stop], str) or not mapping[stop] for stop in stops_used):
            raise InvalidFeedError("Station mapping has empty or invalid station IDs")

        canonical_ids = _load_canonical_station_ids(mapping_path)
        unknown_canonical = {mapping[stop] for stop in stops_used} - canonical_ids
        if unknown_canonical:
            raise InvalidFeedError(
                f"Unknown canonical station IDs ({len(unknown_canonical)}): "
                f"{sorted(unknown_canonical)[:10]}"
            )

        start, end = get_supported_date_range(connection)
        if end < start:
            raise InvalidFeedError("GTFS date range is reversed")

    if current.is_file():
        with closing(sqlite3.connect(current)) as connection:
            try:
                _, previous_end = get_supported_date_range(connection)
            except (ValueError, sqlite3.Error):
                LOG.warning("Existing database has no readable timetable range")
            else:
                if end < previous_end:
                    raise InvalidFeedError(
                        f"New timetable ends {end}, earlier than installed timetable {previous_end}"
                    )
    return start, end


def _installed_valid_until(db_path: Path, version: dict) -> date | None:
    """Use SQLite timetable range as fallback for legacy DBs."""
    if not db_path.is_file():
        return None
    if version.get("valid_until"):
        try:
            return date.fromisoformat(version["valid_until"])
        except ValueError:
            pass
    try:
        with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
            _, end = get_supported_date_range(connection)
        return end
    except (ValueError, sqlite3.Error):
        return None


def _check_interval(valid_until: date | None, now: datetime) -> timedelta:
    """3h normally, 1h in last 24h or after expiry."""
    if valid_until is None:
        return URGENT_INTERVAL
    local_now = now.astimezone(VIENNA)
    # Midnight on the calendar day after the last GTFS service date.
    expiry = datetime.combine(valid_until + timedelta(days=1), time.min, tzinfo=VIENNA)
    # UTC timestamps avoid DST clock ambiguities during the transition.
    remaining = expiry.astimezone(timezone.utc) - local_now.astimezone(timezone.utc)
    return URGENT_INTERVAL if remaining <= timedelta(days=1) else NORMAL_INTERVAL


def _check_due(db_path: Path, state: dict, version: dict, now: datetime) -> bool:
    if not db_path.is_file():
        return True
    raw = state.get("last_checked_at")
    if not isinstance(raw, str):
        return True
    try:
        last_checked = datetime.fromisoformat(raw)
        if last_checked.tzinfo is None:
            return True
    except ValueError:
        return True
    elapsed = now.astimezone(timezone.utc) - last_checked.astimezone(timezone.utc)
    return elapsed < timedelta(0) or elapsed >= _check_interval(
        _installed_valid_until(db_path, version), now
    )


@contextmanager
def _update_lock(db_path: Path):
    """Single-host OS file lock released automatically on process exit."""
    lock_path = db_path.with_suffix(".gtfs-update.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as file:
        file.seek(0, os.SEEK_END)
        if file.tell() == 0:
            file.write(b"0")
            file.flush()
        file.seek(0)
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise UpdateAlreadyRunning(f"GTFS updater already running: {lock_path}") from exc
            try:
                yield
            finally:
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise UpdateAlreadyRunning(f"GTFS updater already running: {lock_path}") from exc
            try:
                yield
            finally:
                fcntl.flock(file.fileno(), fcntl.LOCK_UN)


def check_for_update(
    db_path: Path = DB_PATH,
    metadata_path: Path | None = None,
    mapping_path: Path = STOP_MAPPING_PATH,
    *,
    respect_schedule: bool = False,
    now: datetime | None = None,
) -> str:
    """Return skipped/unchanged/updated; failures raise and preserve old DB.

    Direct calls preserve the earlier API (always check). For scheduler use
    respect_schedule=True. `now` is injectable for deterministic tests.
    """
    db_path = Path(db_path)
    metadata_path = Path(metadata_path) if metadata_path is not None else db_path.with_suffix(".gtfs-state.json")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone aware")

    with _update_lock(db_path):
        state = _read_metadata(metadata_path)
        version = _read_feed_version(db_path)
        if respect_schedule and not _check_due(db_path, state, version, now):
            LOG.info("GTFS check not due yet")
            return "skipped"

        # Only trust HTTP validators belonging to the currently installed DB.
        trusted = db_path.is_file() and bool(version.get("sha256")) and version.get("source") == FEED_URL
        fd, zip_name = tempfile.mkstemp(prefix=".gtfs-download-", suffix=".zip", dir=db_path.parent)
        os.close(fd)
        zip_path = Path(zip_name)
        fd, candidate_name = tempfile.mkstemp(prefix=".gtfs-candidate-", suffix=".db", dir=db_path.parent)
        os.close(fd)
        candidate = Path(candidate_name)
        candidate.unlink()
        try:
            try:
                downloaded, headers, fingerprint = _download(
                    zip_path,
                    version.get("etag") if trusted else None,
                    version.get("last_modified") if trusted else None,
                )
                if not downloaded:
                    LOG.info("GTFS feed unchanged (HTTP 304)")
                    result = "unchanged"
                elif trusted and fingerprint == version.get("sha256"):
                    LOG.info("GTFS feed unchanged (SHA-256 match)")
                    result = "unchanged"
                else:
                    import_gtfs(zip_path, candidate)
                    start, end = _validate_candidate(candidate, db_path, mapping_path)
                    _write_feed_version(candidate, fingerprint, headers, start, end)
                    os.replace(candidate, db_path)
                    LOG.info("Activated GTFS timetable valid %s through %s", start, end)
                    result = "updated"
            except Exception as exc:
                # Record diagnostic failure, but DO NOT advance last_checked_at.
                try:
                    _save_metadata(metadata_path, {
                        **state,
                        "last_error_at": now.isoformat(),
                        "last_error": f"{type(exc).__name__}: {exc}",
                    })
                except OSError:
                    LOG.exception("Could not record GTFS check failure")
                raise

            # Operational state is best-effort; installed version lives in the DB.
            # After a crash here, next invocation will re-check safely.
            try:
                _save_metadata(metadata_path, {
                    **state,
                    "last_checked_at": now.isoformat(),
                    "last_result": result,
                    "last_error": None,
                    "last_error_at": None,
                })
            except OSError:
                LOG.exception("Could not record GTFS check status")
            return result
        finally:
            zip_path.unlink(missing_ok=True)
            candidate.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Check for Wiener Linien GTFS updates")
    parser.add_argument("--force", action="store_true", help="Ignore check frequency and contact the feed now")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    result = check_for_update(respect_schedule=not args.force)
    print(f"GTFS update result: {result}")


if __name__ == "__main__":
    main()
