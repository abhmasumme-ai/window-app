import asyncio
import hashlib
import hmac
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg


SESSION_TTL = timedelta(hours=12)
TICKET_TTL = timedelta(seconds=30)
ENTITY_PUSH_TOKEN_KEY = "entitysports_push_token"
_DEVICE_MAC_RE = re.compile(r"^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$")


class DeviceMacMismatchError(Exception):
    pass


def normalize_device_mac(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("device MAC address is required")
    mac = value.strip().replace("-", ":").upper()
    if not _DEVICE_MAC_RE.fullmatch(mac):
        raise ValueError("device MAC address must contain six hexadecimal octets")
    return mac


def hash_password(password: str) -> str:
    if not password or len(password) > 1024:
        raise ValueError("password must be between 1 and 1024 characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=1 << 14, r=8, p=1, dklen=32,
        maxmem=64 * 1024 * 1024,
    )
    return f"scrypt$16384$8$1${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, n, r, p, salt_hex, digest_hex = encoded.split("$")
        if algorithm != "scrypt":
            return False
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.scrypt(
            password.encode("utf-8"), salt=bytes.fromhex(salt_hex),
            n=int(n), r=int(r), p=int(p), dklen=len(expected),
            maxmem=64 * 1024 * 1024,
        )
    except (ValueError, TypeError, MemoryError):
        return False
    return hmac.compare_digest(actual, expected)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class AuthStore:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    @classmethod
    async def connect(cls, dsn: str):
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=10)
        store = cls(pool)
        await store.initialize()
        return store

    async def initialize(self) -> None:
        await self.pool.execute(
            """
            CREATE TABLE IF NOT EXISTS app_users (
                id BIGSERIAL PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                device_mac TEXT,
                approved BOOLEAN NOT NULL DEFAULT FALSE,
                disabled BOOLEAN NOT NULL DEFAULT FALSE,
                role TEXT NOT NULL DEFAULT 'user',
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        await self.pool.execute(
            """
            CREATE TABLE IF NOT EXISTS app_sessions (
                id UUID PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
                token_hash TEXT NOT NULL UNIQUE,
                expires_at TIMESTAMPTZ NOT NULL,
                client_type TEXT NOT NULL DEFAULT 'legacy',
                device_mac TEXT,
                revoked_at TIMESTAMPTZ
            )
            """
        )
        await self.pool.execute(
            "ALTER TABLE app_users ADD COLUMN IF NOT EXISTS device_mac TEXT"
        )
        await self.pool.execute(
            """
            ALTER TABLE app_sessions
            ADD COLUMN IF NOT EXISTS client_type TEXT NOT NULL DEFAULT 'legacy'
            """
        )
        await self.pool.execute(
            "ALTER TABLE app_sessions ADD COLUMN IF NOT EXISTS device_mac TEXT"
        )
        await self.pool.execute(
            """
            UPDATE app_sessions
            SET revoked_at = now()
            WHERE client_type = 'legacy' AND revoked_at IS NULL
            """
        )
        await self.pool.execute(
            """
            CREATE TABLE IF NOT EXISTS app_ws_tickets (
                ticket_hash TEXT PRIMARY KEY,
                session_id UUID NOT NULL REFERENCES app_sessions(id) ON DELETE CASCADE,
                expires_at TIMESTAMPTZ NOT NULL,
                consumed_at TIMESTAMPTZ
            )
            """
        )
        await self.pool.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                setting_key TEXT PRIMARY KEY,
                setting_value TEXT NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        await self.pool.execute(
            "CREATE INDEX IF NOT EXISTS app_sessions_user_id_idx ON app_sessions(user_id)"
        )
        await self.pool.execute(
            "CREATE INDEX IF NOT EXISTS app_ws_tickets_session_id_idx ON app_ws_tickets(session_id)"
        )
        await self.pool.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS app_users_username_lower_idx "
            "ON app_users (lower(username))"
        )
        await self.pool.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS app_users_email_lower_idx "
            "ON app_users (lower(email))"
        )

    async def seed_entity_push_token(self, token: str) -> None:
        token = token.strip()
        if not token:
            return
        if len(token) > 4096:
            raise ValueError("EntitySports push token must be 1-4096 characters")
        await self.pool.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES ($1, $2)
            ON CONFLICT (setting_key) DO NOTHING
            """,
            ENTITY_PUSH_TOKEN_KEY, token,
        )

    async def get_entity_push_token(self) -> str | None:
        return await self.pool.fetchval(
            "SELECT setting_value FROM app_settings WHERE setting_key = $1",
            ENTITY_PUSH_TOKEN_KEY,
        )

    async def set_entity_push_token(self, token: str) -> None:
        token = token.strip()
        if not token or len(token) > 4096:
            raise ValueError("EntitySports push token must be 1-4096 characters")
        await self.pool.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES ($1, $2)
            ON CONFLICT (setting_key) DO UPDATE
            SET setting_value = EXCLUDED.setting_value, updated_at = now()
            """,
            ENTITY_PUSH_TOKEN_KEY, token,
        )

    async def bootstrap_admin(self, username: str, email: str, password: str) -> None:
        password_hash = await asyncio.to_thread(hash_password, password)
        await self.pool.execute(
            """
            INSERT INTO app_users (username, email, password_hash, approved, role)
            VALUES ($1, $2, $3, TRUE, 'admin')
            ON CONFLICT DO NOTHING
            """,
            username.strip(), email.strip().lower(), password_hash,
        )

    async def register_user(self, username: str, email: str, password: str) -> dict:
        password_hash = await asyncio.to_thread(hash_password, password)
        try:
            row = await self.pool.fetchrow(
                """
                INSERT INTO app_users (username, email, password_hash, approved, role)
                VALUES ($1, $2, $3, TRUE, 'user')
                RETURNING username, email, role
                """,
                username.strip(), email.strip().lower(), password_hash,
            )
        except asyncpg.UniqueViolationError as e:
            raise ValueError("Username or email is already registered") from e
        return dict(row)

    async def create_managed_user(
        self,
        username: str,
        email: str,
        password: str,
        *,
        role: str = "user",
        approved: bool = True,
        disabled: bool = False,
    ) -> dict:
        if role not in ("admin", "user"):
            raise ValueError("role must be admin or user")
        password_hash = await asyncio.to_thread(hash_password, password)
        try:
            row = await self.pool.fetchrow(
                """
                INSERT INTO app_users (
                    username, email, password_hash, approved, disabled, role
                )
                VALUES ($1, $2, $3, $4, $5, $6)
                RETURNING id, username, email, approved, disabled, role, created_at,
                          device_mac
                """,
                username.strip(), email.strip().lower(), password_hash,
                approved, disabled, role,
            )
        except asyncpg.UniqueViolationError as e:
            raise ValueError("Username or email is already registered") from e
        return dict(row)

    async def list_users(self) -> list[dict]:
        rows = await self.pool.fetch(
            """
            SELECT u.id, u.username, u.email, u.approved, u.disabled,
                   u.role, u.created_at, u.device_mac,
                   COUNT(s.id) FILTER (
                       WHERE s.revoked_at IS NULL AND s.expires_at > now()
                   ) AS active_sessions
            FROM app_users u
            LEFT JOIN app_sessions s ON s.user_id = u.id
            GROUP BY u.id
            ORDER BY u.created_at DESC, u.id DESC
            """
        )
        return [dict(row) for row in rows]

    async def update_user(
        self,
        user_id: int,
        *,
        role: str,
        approved: bool,
        disabled: bool,
    ) -> dict:
        if role not in ("admin", "user"):
            raise ValueError("role must be admin or user")
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    UPDATE app_users
                    SET role = $2, approved = $3, disabled = $4
                    WHERE id = $1
                    RETURNING id, username, email, approved, disabled, role, created_at,
                              device_mac
                    """,
                    user_id, role, approved, disabled,
                )
                if row is None:
                    raise LookupError("user not found")
                remaining_admins = await connection.fetchval(
                    """
                    SELECT COUNT(*)
                    FROM app_users
                    WHERE role = 'admin' AND approved = TRUE AND disabled = FALSE
                    """
                )
                if remaining_admins == 0:
                    raise ValueError("At least one active admin is required")
                return dict(row)

    async def reset_user_password(self, user_id: int, password: str) -> bool:
        password_hash = await asyncio.to_thread(hash_password, password)
        result = await self.pool.execute(
            "UPDATE app_users SET password_hash = $2 WHERE id = $1",
            user_id, password_hash,
        )
        return result.endswith(" 1")

    async def revoke_user_sessions(self, user_id: int) -> int:
        result = await self.pool.execute(
            """
            UPDATE app_sessions
            SET revoked_at = now()
            WHERE user_id = $1 AND revoked_at IS NULL
            """,
            user_id,
        )
        return int(result.rsplit(" ", 1)[-1])

    async def session_ids_for_user(self, user_id: int) -> list[str]:
        rows = await self.pool.fetch(
            "SELECT id::text AS id FROM app_sessions WHERE user_id = $1",
            user_id,
        )
        return [row["id"] for row in rows]

    async def reset_user_device(self, user_id: int) -> list[str] | None:
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                user = await connection.fetchrow(
                    "SELECT id FROM app_users WHERE id = $1 FOR UPDATE",
                    user_id,
                )
                if user is None:
                    return None
                rows = await connection.fetch(
                    """
                    SELECT id::text AS id FROM app_sessions
                    WHERE user_id = $1 AND revoked_at IS NULL
                    """,
                    user_id,
                )
                await connection.execute(
                    "UPDATE app_users SET device_mac = NULL WHERE id = $1",
                    user_id,
                )
                await connection.execute(
                    """
                    UPDATE app_sessions SET revoked_at = now()
                    WHERE user_id = $1 AND revoked_at IS NULL
                    """,
                    user_id,
                )
                return [row["id"] for row in rows]

    async def delete_user(self, user_id: int, actor_user_id: int) -> bool:
        if user_id == actor_user_id:
            raise ValueError("You cannot delete your own admin account")
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    "SELECT role FROM app_users WHERE id = $1 FOR UPDATE",
                    user_id,
                )
                if row is None:
                    return False
                if row["role"] == "admin":
                    remaining_admins = await connection.fetchval(
                        """
                        SELECT COUNT(*)
                        FROM app_users
                        WHERE role = 'admin' AND approved = TRUE AND disabled = FALSE
                          AND id <> $1
                        """,
                        user_id,
                    )
                    if remaining_admins == 0:
                        raise ValueError("At least one active admin is required")
                result = await connection.execute(
                    "DELETE FROM app_users WHERE id = $1",
                    user_id,
                )
                return result.endswith(" 1")

    async def database_stats(self) -> dict:
        row = await self.pool.fetchrow(
            """
            SELECT current_database() AS database_name,
                   pg_size_pretty(pg_database_size(current_database())) AS database_size,
                   now() AS server_time
            """
        )
        counts = await self.pool.fetchrow(
            """
            SELECT
                (SELECT COUNT(*) FROM app_users) AS users,
                (SELECT COUNT(*) FROM app_users WHERE approved = TRUE) AS approved_users,
                (SELECT COUNT(*) FROM app_users WHERE disabled = TRUE) AS disabled_users,
                (SELECT COUNT(*) FROM app_users WHERE role = 'admin') AS admins,
                (SELECT COUNT(*) FROM app_sessions) AS sessions,
                (SELECT COUNT(*) FROM app_sessions
                 WHERE revoked_at IS NULL AND expires_at > now()) AS active_sessions,
                (SELECT COUNT(*) FROM app_ws_tickets) AS ws_tickets
            """
        )
        return {
            "database_name": row["database_name"],
            "database_size": row["database_size"],
            "server_time": row["server_time"].isoformat(),
            **dict(counts),
        }

    async def authenticate(
        self,
        identifier: str,
        password: str,
        *,
        admin_only: bool = False,
    ):
        row = await self.pool.fetchrow(
            """
            SELECT id, username, email, password_hash, role
            FROM app_users
            WHERE (lower(username) = lower($1) OR lower(email) = lower($1))
              AND approved = TRUE AND disabled = FALSE
            LIMIT 1
            """,
            identifier.strip(),
        )
        if row is None or (admin_only and row["role"] != "admin"):
            return None
        if not await asyncio.to_thread(verify_password, password, row["password_hash"]):
            return None

        session_uuid = uuid.uuid4()
        access_token = "ses_" + secrets.token_urlsafe(32)
        expires_at = datetime.now(timezone.utc) + SESSION_TTL
        await self.pool.execute(
            """
            INSERT INTO app_sessions (
                id, user_id, token_hash, expires_at, client_type
            )
            VALUES ($1, $2, $3, $4, 'admin')
            """,
            session_uuid, row["id"], _token_hash(access_token), expires_at,
        )
        return {
            "access_token": access_token,
            "session_id": str(session_uuid),
            "expires_at": expires_at.isoformat(),
            "user": {
                "username": row["username"],
                "email": row["email"],
                "role": row["role"],
            },
        }

    async def authenticate_desktop(
        self,
        identifier: str,
        password: str,
        device_mac: str,
    ) -> dict | None:
        device_mac = normalize_device_mac(device_mac)
        row = await self.pool.fetchrow(
            """
            SELECT id, username, email, password_hash, role
            FROM app_users
            WHERE (lower(username) = lower($1) OR lower(email) = lower($1))
              AND approved = TRUE AND disabled = FALSE
            LIMIT 1
            """,
            identifier.strip(),
        )
        if row is None:
            return None
        if not await asyncio.to_thread(verify_password, password, row["password_hash"]):
            return None

        async with self.pool.acquire() as connection:
            async with connection.transaction():
                user = await connection.fetchrow(
                    """
                    SELECT id, username, email, password_hash, role, device_mac
                    FROM app_users
                    WHERE id = $1 AND approved = TRUE AND disabled = FALSE
                    FOR UPDATE
                    """,
                    row["id"],
                )
                if user is None:
                    return None
                if user["password_hash"] != row["password_hash"]:
                    return None

                registered_mac = user["device_mac"]
                if registered_mac:
                    if normalize_device_mac(registered_mac) != device_mac:
                        raise DeviceMacMismatchError
                else:
                    await connection.execute(
                        "UPDATE app_users SET device_mac = $2 WHERE id = $1",
                        user["id"], device_mac,
                    )

                session_uuid = uuid.uuid4()
                access_token = "ses_" + secrets.token_urlsafe(32)
                expires_at = datetime.now(timezone.utc) + SESSION_TTL
                await connection.execute(
                    """
                    INSERT INTO app_sessions (
                        id, user_id, token_hash, expires_at, client_type, device_mac
                    )
                    VALUES ($1, $2, $3, $4, 'desktop', $5)
                    """,
                    session_uuid, user["id"], _token_hash(access_token),
                    expires_at, device_mac,
                )

        return {
            "access_token": access_token,
            "session_id": str(session_uuid),
            "expires_at": expires_at.isoformat(),
            "user": {
                "username": user["username"],
                "email": user["email"],
                "role": user["role"],
            },
        }

    async def find_session(self, access_token: str):
        return await self.pool.fetchrow(
            """
            SELECT s.id, s.user_id, u.username, u.email, u.role,
                   s.client_type, s.device_mac,
                   u.device_mac AS registered_device_mac
            FROM app_sessions s
            JOIN app_users u ON u.id = s.user_id
            WHERE s.token_hash = $1 AND s.revoked_at IS NULL
              AND s.expires_at > now() AND u.approved = TRUE AND u.disabled = FALSE
            """,
            _token_hash(access_token),
        )

    async def create_ticket(self, access_token: str):
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                session = await connection.fetchrow(
                    """
                    SELECT s.id
                    FROM app_sessions s
                    JOIN app_users u ON u.id = s.user_id
                    WHERE s.token_hash = $1 AND s.revoked_at IS NULL
                      AND s.expires_at > now() AND u.approved = TRUE AND u.disabled = FALSE
                    FOR UPDATE OF s
                    """,
                    _token_hash(access_token),
                )
                if session is None:
                    return None
                ticket = "wst_" + secrets.token_urlsafe(32)
                await connection.execute(
                    """
                    INSERT INTO app_ws_tickets (ticket_hash, session_id, expires_at)
                    VALUES ($1, $2, $3)
                    """,
                    _token_hash(ticket), session["id"],
                    datetime.now(timezone.utc) + TICKET_TTL,
                )
                return ticket

    async def consume_ticket(self, ticket: str):
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    UPDATE app_ws_tickets t
                    SET consumed_at = now()
                    FROM app_sessions s
                    JOIN app_users u ON u.id = s.user_id
                    WHERE t.ticket_hash = $1 AND t.session_id = s.id
                      AND t.consumed_at IS NULL AND t.expires_at > now()
                      AND s.revoked_at IS NULL AND s.expires_at > now()
                      AND u.approved = TRUE AND u.disabled = FALSE
                    RETURNING s.id, u.username
                    """,
                    _token_hash(ticket),
                )
                if row is None:
                    return None
                return {"session_id": str(row["id"]), "username": row["username"]}

    async def revoke_session(self, access_token: str):
        return await self.pool.fetchrow(
            """
            UPDATE app_sessions
            SET revoked_at = now()
            WHERE token_hash = $1 AND revoked_at IS NULL
            RETURNING id
            """,
            _token_hash(access_token),
        )

    async def close(self) -> None:
        await self.pool.close()
