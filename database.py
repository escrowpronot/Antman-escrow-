import asyncpg
from decimal import Decimal
from typing import Optional
from config import DATABASE_URL


class Database:
    def __init__(self):
        self.pool: Optional[asyncpg.Pool] = None

    async def connect(self):
        self.pool = await asyncpg.create_pool(
            dsn=DATABASE_URL,
            min_size=1,
            max_size=10,
            command_timeout=30,
        )
        await self.init_tables()

    async def close(self):
        if self.pool:
            await self.pool.close()

    async def init_tables(self):
        async with self.pool.acquire() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS users_cache (
                    user_id BIGINT PRIMARY KEY,
                    username TEXT,
                    full_name TEXT NOT NULL,
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                );

                CREATE INDEX IF NOT EXISTS idx_users_username
                ON users_cache (LOWER(username));

                CREATE TABLE IF NOT EXISTS deals (
                    id SERIAL PRIMARY KEY,
                    trade_id TEXT UNIQUE NOT NULL,
                    chat_id BIGINT NOT NULL,
                    form_message_id BIGINT NOT NULL,
                    deal_card_msg_id BIGINT,
                    deal_info TEXT,
                    payment_method TEXT,
                    buyer_username TEXT,
                    buyer_id BIGINT,
                    seller_username TEXT,
                    seller_id BIGINT,
                    admin_id BIGINT NOT NULL,
                    admin_username TEXT,
                    admin_name TEXT,
                    currency TEXT NOT NULL CHECK (currency IN ('INR', 'USDT')),
                    deal_amount NUMERIC(18, 2) NOT NULL,
                    fee_amount NUMERIC(18, 2) NOT NULL,
                    total_received NUMERIC(18, 2) NOT NULL,
                    released_amount NUMERIC(18, 2) NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'ACTIVE'
                        CHECK (status IN ('ACTIVE', 'COMPLETED', 'REFUNDED', 'CANCELLED')),
                    closed_by BIGINT,
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    closed_at TIMESTAMPTZ
                );

                -- Safe non-destructive migration: allow reusing a form message after /cancel
                DO $$
                DECLARE
                    cname TEXT;
                BEGIN
                    SELECT con.conname INTO cname
                    FROM pg_constraint con
                    JOIN pg_class rel ON rel.oid = con.conrelid
                    JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
                    JOIN pg_attribute att ON att.attrelid = rel.oid AND att.attnum = ANY(con.conkey)
                    WHERE nsp.nspname = current_schema()
                      AND rel.relname = 'deals'
                      AND con.contype = 'u'
                      AND att.attname = 'form_message_id'
                      AND array_length(con.conkey, 1) = 1
                    LIMIT 1;

                    IF cname IS NOT NULL THEN
                        EXECUTE format('ALTER TABLE deals DROP CONSTRAINT %I', cname);
                    END IF;
                END $$;

                CREATE UNIQUE INDEX IF NOT EXISTS idx_deals_form_msg_not_cancelled
                ON deals (form_message_id)
                WHERE status != 'CANCELLED';

                CREATE TABLE IF NOT EXISTS partial_releases (
                    id SERIAL PRIMARY KEY,
                    trade_id TEXT NOT NULL REFERENCES deals(trade_id) ON DELETE CASCADE,
                    amount NUMERIC(18, 2) NOT NULL,
                    released_by BIGINT NOT NULL,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                );
            """)

    async def upsert_user(self, user_id: int, username: Optional[str], full_name: Optional[str] = None):
        clean_username = username.lstrip("@").lower() if username else None
        safe_name = full_name or "User"
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO users_cache (user_id, username, full_name, updated_at)
                VALUES ($1, $2, $3, NOW())
                ON CONFLICT (user_id) DO UPDATE SET
                    username = COALESCE(EXCLUDED.username, users_cache.username),
                    full_name = EXCLUDED.full_name,
                    updated_at = NOW();
            """, user_id, clean_username, safe_name)

    async def get_user_id_by_username(self, username: str) -> Optional[int]:
        if not username:
            return None
        clean = username.lstrip("@").lower()
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT user_id FROM users_cache WHERE LOWER(username) = $1 LIMIT 1;",
                clean,
            )
            return row["user_id"] if row else None

    async def get_deal_by_form_msg(self, form_message_id: int):
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                "SELECT * FROM deals WHERE form_message_id = $1 AND status != 'CANCELLED';",
                form_message_id,
            )

    async def get_deal_by_trade_id(self, trade_id: str):
        tid = trade_id.upper().lstrip("#")
        if not tid.startswith("TID"):
            tid = f"TID{tid}"
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                "SELECT * FROM deals WHERE trade_id = $1;",
                tid,
            )

    async def get_deal_by_card_msg(self, msg_id: int):
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                "SELECT * FROM deals WHERE deal_card_msg_id = $1;",
                msg_id,
            )

    async def create_deal(self, data: dict):
        async with self.pool.acquire() as conn:
            return await conn.fetchrow("""
                INSERT INTO deals (
                    trade_id, chat_id, form_message_id, deal_card_msg_id,
                    deal_info, payment_method, buyer_username, buyer_id,
                    seller_username, seller_id, admin_id, admin_username,
                    admin_name, currency, deal_amount, fee_amount, total_received
                ) VALUES (
                    $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                    $11, $12, $13, $14, $15, $16, $17
                ) RETURNING *;
            """,
                data["trade_id"], data["chat_id"], data["form_message_id"],
                data["deal_card_msg_id"], data["deal_info"], data["payment_method"],
                data["buyer_username"], data["buyer_id"], data["seller_username"],
                data["seller_id"], data["admin_id"], data["admin_username"],
                data["admin_name"], data["currency"], data["deal_amount"],
                data["fee_amount"], data["total_received"],
            )

    async def set_card_msg_id(self, trade_id: str, msg_id: int):
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE deals SET deal_card_msg_id = $1 WHERE trade_id = $2;",
                msg_id, trade_id,
            )

    async def add_partial_release(self, trade_id: str, amount: Decimal, actor_id: int):
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                deal = await conn.fetchrow(
                    "SELECT * FROM deals WHERE trade_id = $1 FOR UPDATE;",
                    trade_id,
                )
                if not deal or deal["status"] != "ACTIVE":
                    return None, "Deal active nahi hai."

                remaining = deal["deal_amount"] - deal["released_amount"]
                if amount <= 0 or amount > remaining:
                    return None, f"Invalid amount. Remaining holding sirf {remaining:.2f} hai."

                new_released = deal["released_amount"] + amount
                await conn.execute(
                    "INSERT INTO partial_releases (trade_id, amount, released_by) VALUES ($1, $2, $3);",
                    trade_id, amount, actor_id,
                )

                if new_released >= deal["deal_amount"]:
                    updated = await conn.fetchrow("""
                        UPDATE deals
                        SET released_amount = $1, status = 'COMPLETED',
                            closed_by = $2, closed_at = NOW()
                        WHERE trade_id = $3 RETURNING *;
                    """, new_released, actor_id, trade_id)
                else:
                    updated = await conn.fetchrow("""
                        UPDATE deals
                        SET released_amount = $1
                        WHERE trade_id = $2 RETURNING *;
                    """, new_released, trade_id)

                return updated, None

    async def finalize_deal(self, trade_id: str, new_status: str, actor_id: int):
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                deal = await conn.fetchrow(
                    "SELECT * FROM deals WHERE trade_id = $1 FOR UPDATE;",
                    trade_id,
                )
                if not deal:
                    return None, "Trade ID nahi mili."
                if deal["status"] != "ACTIVE":
                    return None, f"Yeh deal pehle hi {deal['status']} ho chuki hai."

                released_val = deal["deal_amount"] if new_status == "COMPLETED" else deal["released_amount"]
                updated = await conn.fetchrow("""
                    UPDATE deals
                    SET status = $1, released_amount = $2,
                        closed_by = $3, closed_at = NOW()
                    WHERE trade_id = $4 RETURNING *;
                """, new_status, released_val, actor_id, trade_id)
                return updated, None

    async def get_holdings(self, today_only: bool = False):
        """Returns active holdings per admin (INR and USDT separate)."""
        date_filter = """
            AND (d.created_at AT TIME ZONE 'Asia/Kolkata')::date
                = (NOW() AT TIME ZONE 'Asia/Kolkata')::date
        """ if today_only else ""

        query = f"""
            SELECT
                d.admin_id,
                COALESCE(u.full_name, d.admin_name, 'Admin') AS full_name,
                COALESCE(u.username, d.admin_username) AS username,
                COALESCE(SUM(CASE WHEN d.currency = 'INR' THEN (d.deal_amount - d.released_amount) ELSE 0 END), 0) AS inr_hold,
                COALESCE(SUM(CASE WHEN d.currency = 'USDT' THEN (d.deal_amount - d.released_amount) ELSE 0 END), 0) AS usdt_hold,
                COUNT(*) AS active_deals
            FROM deals d
            LEFT JOIN users_cache u ON d.admin_id = u.user_id
            WHERE d.status = 'ACTIVE' {date_filter}
            GROUP BY d.admin_id, u.full_name, u.username, d.admin_name, d.admin_username
            ORDER BY inr_hold DESC, usdt_hold DESC;
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(query)

    async def get_all_time_volume(self):
        """Returns all-time COMPLETED + REFUNDED volume per admin."""
        query = """
            SELECT
                d.admin_id,
                COALESCE(u.full_name, d.admin_name, 'Admin') AS full_name,
                COALESCE(u.username, d.admin_username) AS username,
                COALESCE(SUM(CASE WHEN d.currency = 'INR' THEN d.deal_amount ELSE 0 END), 0) AS inr_vol,
                COALESCE(SUM(CASE WHEN d.currency = 'USDT' THEN d.deal_amount ELSE 0 END), 0) AS usdt_vol,
                COUNT(*) AS total_deals
            FROM deals d
            LEFT JOIN users_cache u ON d.admin_id = u.user_id
            WHERE d.status IN ('COMPLETED', 'REFUNDED')
            GROUP BY d.admin_id, u.full_name, u.username, d.admin_name, d.admin_username
            ORDER BY inr_vol DESC, usdt_vol DESC;
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(query)

    async def get_pending_deals(self):
        async with self.pool.acquire() as conn:
            return await conn.fetch("""
                SELECT d.*, COALESCE(u.username, d.admin_username) AS live_admin_username
                FROM deals d
                LEFT JOIN users_cache u ON d.admin_id = u.user_id
                WHERE d.status = 'ACTIVE'
                ORDER BY d.created_at ASC;
            """)

    async def get_nightly_summary(self):
        async with self.pool.acquire() as conn:
            completed = await conn.fetchrow("""
                SELECT
                    COUNT(*) AS cnt,
                    COALESCE(SUM(CASE WHEN currency = 'INR' THEN deal_amount ELSE 0 END), 0) AS inr,
                    COALESCE(SUM(CASE WHEN currency = 'USDT' THEN deal_amount ELSE 0 END), 0) AS usdt
                FROM deals
                WHERE status = 'COMPLETED'
                  AND (closed_at AT TIME ZONE 'Asia/Kolkata')::date
                      = (NOW() AT TIME ZONE 'Asia/Kolkata')::date;
            """)
            refunded = await conn.fetchrow("""
                SELECT
                    COUNT(*) AS cnt,
                    COALESCE(SUM(CASE WHEN currency = 'INR' THEN deal_amount ELSE 0 END), 0) AS inr,
                    COALESCE(SUM(CASE WHEN currency = 'USDT' THEN deal_amount ELSE 0 END), 0) AS usdt
                FROM deals
                WHERE status = 'REFUNDED'
                  AND (closed_at AT TIME ZONE 'Asia/Kolkata')::date
                      = (NOW() AT TIME ZONE 'Asia/Kolkata')::date;
            """)
            pending = await conn.fetchrow("""
                SELECT
                    COUNT(*) AS cnt,
                    COALESCE(SUM(CASE WHEN currency = 'INR' THEN (deal_amount - released_amount) ELSE 0 END), 0) AS inr,
                    COALESCE(SUM(CASE WHEN currency = 'USDT' THEN (deal_amount - released_amount) ELSE 0 END), 0) AS usdt
                FROM deals
                WHERE status = 'ACTIVE';
            """)
            admin_today = await conn.fetch("""
                SELECT
                    COALESCE(u.full_name, d.admin_name, 'Admin') AS full_name,
                    COALESCE(u.username, d.admin_username) AS username,
                    COALESCE(SUM(CASE WHEN d.currency = 'INR' THEN d.deal_amount ELSE 0 END), 0) AS inr,
                    COALESCE(SUM(CASE WHEN d.currency = 'USDT' THEN d.deal_amount ELSE 0 END), 0) AS usdt
                FROM deals d
                LEFT JOIN users_cache u ON d.admin_id = u.user_id
                WHERE d.status IN ('COMPLETED', 'REFUNDED')
                  AND (d.closed_at AT TIME ZONE 'Asia/Kolkata')::date
                      = (NOW() AT TIME ZONE 'Asia/Kolkata')::date
                GROUP BY d.admin_id, u.full_name, u.username, d.admin_name, d.admin_username
                ORDER BY inr DESC, usdt DESC;
            """)
            return completed, refunded, pending, admin_today
