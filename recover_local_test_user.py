import getpass
import sys
import bcrypt
import psycopg2

DB = {
    "host": "127.0.0.1",
    "port": 5432,
    "dbname": "invensight_dev",
    "user": "postgres",
}

username = "localtester"

password = getpass.getpass("Choose a NEW local test password: ")
confirm = getpass.getpass("Confirm password: ")

if password != confirm:
    sys.exit("Passwords do not match. No changes made.")
if not password or len(password) > 200:
    sys.exit("Password must contain 1 to 200 characters.")
if len(password.encode("utf-8")) > 72:
    sys.exit("Use a password of at most 72 UTF-8 bytes.")

password_hash = bcrypt.hashpw(
    password.encode("utf-8"), bcrypt.gensalt()
).decode("utf-8")
del password, confirm

conn = psycopg2.connect(**DB)

try:
    conn.autocommit = False
    with conn.cursor() as cur:
        cur.execute(
            "SELECT current_database(), inet_server_addr()::text, inet_server_port()"
        )
        database, address, port = cur.fetchone()

        if database != "invensight_dev" or address not in (
            "127.0.0.1", "127.0.0.1/32", "::1", "::1/128"
        ):
            raise RuntimeError("Safety check failed; expected local database.")

        cur.execute(
            """
            UPDATE public.users
            SET password_hash = %s,
                is_active = TRUE,
                failed_attempts = 0,
                must_change_password = FALSE,
                totp_enabled = FALSE
            WHERE LOWER(username) = LOWER(%s)
            RETURNING user_id, username, is_active, failed_attempts
            """,
            (password_hash, username),
        )
        row = cur.fetchone()

        if not row:
            raise RuntimeError("localtester was not found; no account created.")

        cur.execute(
            """
            INSERT INTO public.system_settings
                (setting_key, setting_value, description)
            VALUES ('mfa_enabled', 'false', 'LOCAL TEST ONLY')
            ON CONFLICT (setting_key)
            DO UPDATE SET setting_value = 'false',
                          description = 'LOCAL TEST ONLY'
            """
        )

    conn.commit()
    print("Local test account recovered successfully.")
    print(f"Database: {database} at {address}:{port}")
    print(f"Username: {row[1]}")
    print(f"Active: {row[2]}")
    print(f"Failed attempts: {row[3]}")
    print("Password: the new password you entered privately.")

except Exception as exc:
    conn.rollback()
    print(f"Recovery failed; changes rolled back: {exc}")
    sys.exit(1)
finally:
    conn.close()
