import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]

DATA_DIR = Path(
    os.getenv(
        "METRO_DATA_DIR",
        str(PROJECT_ROOT / "data"),
    )
)

GTFS_PATH = DATA_DIR / "gtfs.zip"
DB_PATH = DATA_DIR / "metro.db"

SHARED_DIR = PROJECT_ROOT / "shared"

# Data paths
STOP_MAPPING_PATH = Path(
    os.getenv(
        "STOP_MAPPING_PATH",
        str(SHARED_DIR / "gtfs_stop_to_station.json"),
    )
)

# Download settings
GTFS_DOWNLOAD_TIMEOUT = int(
    os.getenv("GTFS_DOWNLOAD_TIMEOUT", "60")
)


# GTFS source
FEED_URL = os.getenv(
    "GTFS_FEED_URL",
    "https://www.wienerlinien.at/ogd_realtime/doku/ogd/gtfs/gtfs.zip",
)
