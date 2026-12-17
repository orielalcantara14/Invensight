import getpass
import sys
import psycopg2

DB_NAME = "invensight_dev"
DB_HOST = "127.0.0.1"
DB_PORT = 5432
DB_USER = "postgres"

password = getpass.getpass("Local PostgreSQL password: ")

try:
    conn = psycopg2.connect(
        host=DB_HOST,
        port=DB_PORT,
        dbname=DB_NAME,
        user=DB_USER,
        password=password,
        connect_timeout=5,
    )
except Exception as exc:
    print(f"Connection failed: {exc}")
    sys.exit(1)

try:
    with conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT current_database(), inet_server_addr()::text
            """)
            db_name, server_addr = cur.fetchone()

            if db_name != "invensight_dev" or server_addr not in (
                "127.0.0.1", "127.0.0.1/32", "::1", "::1/128"
            ):
                raise RuntimeError(
                    f"Safety check failed: database={db_name}, "
                    f"server={server_addr}. No changes made."
                )

            print(f"Safety check passed: {db_name} at {server_addr}")

            cur.execute("""
                CREATE TABLE IF NOT EXISTS public.notifications (
                    notification_id BIGSERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    link TEXT,
                    is_read BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS
                    idx_notifications_user_created
                ON public.notifications (user_id, created_at DESC)
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS public.user_settings (
                    user_id INTEGER NOT NULL,
                    setting_key TEXT NOT NULL,
                    setting_value TEXT,
                    updated_at TIMESTAMPTZ NOT NULL
                        DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (user_id, setting_key)
                )
            """)

            print("Verified/created public.notifications")
            print("Verified/created public.user_settings")
            print("No existing rows were deleted or modified.")

finally:
    conn.close()

