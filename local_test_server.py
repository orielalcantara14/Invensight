import os

# Force local database settings BEFORE importing the application.
# An empty DATABASE_URL prevents database.py from using the remote URL.
os.environ["DATABASE_URL"] = ""
os.environ["DB_HOST"] = "127.0.0.1"
os.environ["DB_PORT"] = "5432"
os.environ["DB_NAME"] = "invensight_dev"
os.environ["DB_USER"] = "postgres"

from main import app
from database import get_connection
from fastapi import HTTPException

# Disable ALL normal startup and shutdown handlers.
app.router.on_startup.clear()
app.router.on_shutdown.clear()

@app.get("/_local_test_health")
def local_test_health():
    try:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT current_database(), inet_server_addr()::text, "
                    "inet_server_port()"
                )
                row = cur.fetchone()

            if (
               row[0] != "invensight_dev"
               or row[1] not in (
                   "127.0.0.1",
                   "127.0.0.1/32",
                   "::1",
                   "::1/128",
                )
            ):
                raise HTTPException(
                    status_code=500,
                    detail="Database safety check failed"
                )

            return {
                "status": "ok",
                "database": row[0],
                "server_address": row[1],
                "server_port": row[2],
            }
        finally:
            conn.close()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=503,
            detail="Local database connection failed"
        )
