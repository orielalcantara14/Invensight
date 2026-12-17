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
    sys.exit("Passwords do not match. No changes were made.")
if not password or len(password) > 200:
    sys.exit("Password must contain 1 to 200 characters.")
if len(password.encode("utf-8")) > 72:
    sys.exit("For bcrypt compatibility, use a password of at most 72 UTF-8 bytes.")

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
            raise RuntimeError(
                "Safety check failed: this is not the expected local database."
            )

        cur.execute(
            "SELECT 1 FROM public.users WHERE LOWER(username) = LOWER(%s)",
            (username,),
        )
        if cur.fetchone():
            raise RuntimeError(
                "The username localtester already exists. No account was changed."
            )

        cur.execute("LOCK TABLE public.users IN EXCLUSIVE MODE")
        cur.execute("SELECT COALESCE(MAX(user_id), 0) + 1 FROM public.users")
        user_id = cur.fetchone()[0]

        cur.execute(
            """
            INSERT INTO public.roles
                (role_name, user_id, permissions_text, status)
            SELECT 'Staff', NULL, '{}', 'Active'
            WHERE NOT EXISTS (
                SELECT 1 FROM public.roles
                WHERE LOWER(role_name) = 'staff' AND user_id IS NULL
            )
            """
        )

        cur.execute(
            """
            INSERT INTO public.users (
                user_id, username, full_name, employee_id, password_hash,
                role, is_active, created_date, last_login, permissions_json,
                email, must_change_password, failed_attempts, totp_enabled
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, TRUE, CURRENT_DATE, NULL,
                '{}'::jsonb, NULL, FALSE, 0, FALSE
            )
            """,
            (
                user_id, username, "Local Test User", 999001,
                password_hash, "Staff",
            ),
        )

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
    print("Local test account created successfully.")
    print(f"Database: {database} at {address}:{port}")
    print(f"Username: {username}")
    print("Password: the one you entered privately")
    print("MFA disabled only in invensight_dev.")

except Exception as exc:
    conn.rollback()
    print(f"Setup failed; changes rolled back: {exc}")
    sys.exit(1)
finally:
    conn.close()
