from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from core.config import settings
from database.models import Base
import logging

logger = logging.getLogger(__name__)

_is_sqlite = settings.DATABASE_URL.startswith("sqlite")

engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    # Driver-level busy timeout (seconds) — wait for the writer lock instead of
    # raising "database is locked" immediately under concurrent fire-and-forget tasks.
    connect_args={"timeout": 30} if _is_sqlite else {},
)

if _is_sqlite:
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, connection_record):
        # WAL allows concurrent readers alongside a single writer; busy_timeout
        # (ms, per-connection) backs off instead of failing on lock contention.
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

async_session = async_sessionmaker(
    bind=engine, class_=AsyncSession, expire_on_commit=False
)


def _apply_light_migrations(conn):
    """Additive, idempotent schema upgrades that create_all() can't do on its
    own (it never ALTERs existing tables). Safe to run on every startup."""
    if not _is_sqlite:
        return
    additions = {
        "groups": {"callback_state": "TEXT DEFAULT 'unknown'"},
        "scheduled_posts": {
            "attempts": "INTEGER NOT NULL DEFAULT 0",
            "claimed_at": "DATETIME",
            "claim_id": "TEXT",
            "content_hash": "TEXT",
        },
        "suggested_posts": {"claimed_at": "DATETIME", "vk_post_id": "BIGINT"},
        "user_contexts": {"human_mode_until": "DATETIME"},
        "content_sources": {"last_success_at": "DATETIME", "last_result": "TEXT"},
        "content_tasks": {"last_attempt_at": "DATETIME"},
        "newsletters": {"offset": "INTEGER DEFAULT 0"},
        "escalations": {"notified": "BOOLEAN DEFAULT 1", "peer_id": "BIGINT"},
    }
    for table, fields in additions.items():
        cols = {r[1] for r in conn.exec_driver_sql(f"PRAGMA table_info({table})")}
        # Legacy campaigns have no per-recipient receipts. Never replay a partial send.
        if table=="newsletters" and "offset" not in cols:
            conn.exec_driver_sql("UPDATE newsletters SET status='uncertain' WHERE status='sending'")
        for field, definition in fields.items():
            if field not in cols:
                conn.exec_driver_sql(f'ALTER TABLE {table} ADD COLUMN "{field}" {definition}')
    conn.exec_driver_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_material ON scheduled_posts(group_id, content_hash)"
    )
    from core.crypto import encrypt_token

    for row_id, raw in conn.exec_driver_sql(
        "SELECT id, value FROM settings WHERE key IN ('widget_token','telegram_bot_token') "
        "AND value != '' AND value NOT LIKE 'enc:%'"
    ).fetchall():
        conn.exec_driver_sql("UPDATE settings SET value=? WHERE id=?", ("enc:" + encrypt_token(raw), row_id))


async def init_db():
    """Create all tables in the database."""
    logger.info("Initializing database...")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_apply_light_migrations)
    logger.info("Database initialized.")
