import getpass
import psycopg2
import bcrypt

conn = psycopg2.connect(
    host="127.0.0.1",
    port=5432,
    dbname="invensight_dev",
    user="postgres",
)

try:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT current_database(), inet_server_addr()::text,
                   username, password_hash, is_active, role
            FROM public.users
            WHERE LOWER(username) = LOWER(%s)
        """, ("localtester",))
        row = cur.fetchone()

        if not row:
            print("RESULT: localtester does not exist in invensight_dev.")
        else:
            db, address, username, stored_hash, active, role = row
            print("Database:", db)
            print("Server:", address)
            print("Username:", username)
            print("Active:", active)
            print("Role:", role)

            if db != "invensight_dev" or address not in (
                "127.0.0.1", "127.0.0.1/32", "::1", "::1/128"
            ):
                print("RESULT: Local database safety check failed.")
            elif not stored_hash:
                print("RESULT: Password hash is missing.")
            else:
                password = getpass.getpass("Enter your test password: ")
                try:
                    valid = bcrypt.checkpw(
                        password.encode("utf-8"),
                        stored_hash.encode("utf-8")
                        if isinstance(stored_hash, str) else stored_hash
                    )
                    print("Password hash verifies:", valid)
                except ValueError:
                    print("RESULT: Stored password hash is malformed.")
                finally:
                    del password
finally:
    conn.close()
