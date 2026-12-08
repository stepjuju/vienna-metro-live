# Vienna Metro Live — Local Docker walkthrough

## Concepts
- Dockerfile builds an image; image is a filesystem + startup command template; container is a running instance.
- Compose defines several services and their network/mounts.
- Docker service names (such as `backend`) resolve within the Compose network, **not from your browser**.
- Bind mount `./data:/app/data` keeps the SQLite DB and GTFS state on your Windows computer.
- Nginx serves the compiled Vite frontend and proxies `/api/...` to `backend:8000`.

## Paths
Your Python `PROJECT_ROOT = Path(__file__).resolve().parents[3]` resolves to `/app` because Python files are copied to `/app/backend/app/...`.
- `/app/backend`: FastAPI app
- `/app/shared`: station mapping + catalog copied in the image
- `/app/data`: mounted to the host repository's `data/` directory

## Installation and verification (PowerShell)
```powershell
docker --version
docker compose version
docker info
```
Start Docker Desktop and choose Linux containers if necessary.

## Build and run
From repo root:
```powershell
docker compose config
docker compose up --build -d
docker compose ps
docker compose logs -f backend
```
Open http://localhost:8080/ and http://localhost:8080/api/timetable/status .
Check the backend directly at http://localhost:8000/health .

## CRITICAL: browser API URLs
Browser requests should use same-origin relative URLs like `/api/trains` and `/api/timetable/status`.
Search for hardcoded endpoints in `frontend/src`:
```powershell
Get-ChildItem frontend/src -Recurse -File | Select-String 'localhost:8000|127\.0\.0\.1:8000|VITE_API|fetch\('
```
If your frontend uses `http://127.0.0.1:8000/api/...`, change its API base to an empty string in the production build and request `/api/...` paths. Docker service name `backend` cannot be used directly in browser URLs.

## If the data folder lacks the DB
```powershell
docker compose run --rm -T backend python -m app.gtfs.updater --force
```
This makes a network request and may download a large ZIP. Confirm your GTFS stop mapping is compatible.

## Inspect logs and enter a container
```powershell
docker compose logs --tail=80 backend
docker compose exec backend python -c "from app.core.config import DB_PATH; print(DB_PATH, DB_PATH.exists())"
docker compose exec backend python -c "from app.core.config import PROJECT_ROOT; print(PROJECT_ROOT)"
```

## Lifecycle
```powershell
docker compose stop             # stop containers
docker compose start            # restart previously created containers
docker compose down             # stop and remove containers, not host ./data
docker compose up -d --build     # rebuild after source code changes
```
Do **not** indiscriminately run `docker system prune --volumes` or delete `data/`; back up `metro.db`.

## Future server
Hourly updates will be triggered by an external systemd timer running `docker compose run --rm -T backend python -m app.gtfs.updater`. They are intentionally NOT started inside the API container.
HTTPS, secrets, backend port exposure, least-privilege users, resource limits and log rotation are future deployment tasks.
