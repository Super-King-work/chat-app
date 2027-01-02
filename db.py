# language: Python, file: db.py
import os
import psycopg2
from psycopg2 import pool
from psycopg2.extras import RealDictCursor

_pool = None

def get_pool():
    global _pool
    if _pool is None:
        dsn = os.environ.get('DATABASE_URL')
        if not dsn:
            raise RuntimeError('DATABASE_URL not set')
        _pool = pool.SimpleConnectionPool(1, 10, dsn)
    return _pool

def get_conn():
    return get_pool().getconn()

def put_conn(conn):
    try:
        get_pool().putconn(conn)
    except psycopg2.pool.PoolError:
        try:
            conn.close()
        except Exception:
            pass

def query(sql, params=None, fetch=True):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params or ())
            if fetch:
                rows = cur.fetchall()
                conn.commit()
                return rows
            conn.commit()
            return None
    finally:
        put_conn(conn)

def init_schema():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    nickname TEXT UNIQUE NOT NULL,
                    nickname_lower TEXT UNIQUE NOT NULL,
                    password_hash TEXT,
                    is_admin BOOLEAN DEFAULT FALSE,
                    is_banned BOOLEAN DEFAULT FALSE,
                    last_read_message_id BIGINT DEFAULT 0,
                    last_seen TIMESTAMPTZ DEFAULT now(),
                    created_at TIMESTAMPTZ DEFAULT now()
                );
                ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT;
                ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin BOOLEAN DEFAULT FALSE;
                ALTER TABLE users ADD COLUMN IF NOT EXISTS is_banned BOOLEAN DEFAULT FALSE;
                ALTER TABLE users ADD COLUMN IF NOT EXISTS last_read_message_id BIGINT DEFAULT 0;
                ALTER TABLE users ADD COLUMN IF NOT EXISTS last_seen TIMESTAMPTZ DEFAULT now();
                CREATE TABLE IF NOT EXISTS devices (
                    id SERIAL PRIMARY KEY,
                    device_id TEXT UNIQUE NOT NULL,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    created_at TIMESTAMPTZ DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id BIGSERIAL PRIMARY KEY,
                    room TEXT NOT NULL,
                    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    text TEXT NOT NULL DEFAULT '',
                    media_key TEXT,
                    media_type TEXT,
                    media_name TEXT,
                    lat DOUBLE PRECISION,
                    lon DOUBLE PRECISION,
                    edited_at TIMESTAMPTZ,
                    deleted_at TIMESTAMPTZ,
                    deleted_by INTEGER REFERENCES users(id),
                    deleted_author BOOLEAN DEFAULT FALSE,
                    created_at TIMESTAMPTZ DEFAULT now()
                );
                ALTER TABLE messages ADD COLUMN IF NOT EXISTS edited_at TIMESTAMPTZ;
                ALTER TABLE messages ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ;
                ALTER TABLE messages ADD COLUMN IF NOT EXISTS deleted_by INTEGER REFERENCES users(id);
                ALTER TABLE messages ADD COLUMN IF NOT EXISTS deleted_author BOOLEAN DEFAULT FALSE;
                ALTER TABLE messages ADD COLUMN IF NOT EXISTS media_key TEXT;
                ALTER TABLE messages ADD COLUMN IF NOT EXISTS media_type TEXT;
                ALTER TABLE messages ADD COLUMN IF NOT EXISTS media_name TEXT;
                ALTER TABLE messages ADD COLUMN IF NOT EXISTS lat DOUBLE PRECISION;
                ALTER TABLE messages ADD COLUMN IF NOT EXISTS lon DOUBLE PRECISION;
                CREATE INDEX IF NOT EXISTS idx_messages_room_id ON messages (room, id DESC);
                CREATE TABLE IF NOT EXISTS group_settings (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    name TEXT DEFAULT 'Friends',
                    logo_key TEXT,
                    updated_at TIMESTAMPTZ DEFAULT now(),
                    CONSTRAINT single_row CHECK (id = 1)
                );
                ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS logo_key TEXT;
                INSERT INTO group_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
                CREATE TABLE IF NOT EXISTS reactions (
                    id BIGSERIAL PRIMARY KEY,
                    message_id BIGINT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    emoji TEXT NOT NULL,
                    created_at TIMESTAMPTZ DEFAULT now(),
                    UNIQUE (message_id, user_id, emoji)
                );
                CREATE INDEX IF NOT EXISTS idx_reactions_message ON reactions (message_id);
                CREATE TABLE IF NOT EXISTS poll_options (
                    id SERIAL PRIMARY KEY,
                    message_id BIGINT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                    option_text TEXT NOT NULL,
                    position INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS poll_votes (
                    id BIGSERIAL PRIMARY KEY,
                    option_id INTEGER NOT NULL REFERENCES poll_options(id) ON DELETE CASCADE,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    created_at TIMESTAMPTZ DEFAULT now(),
                    UNIQUE (option_id, user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_poll_votes_option ON poll_votes (option_id);
            """)
            # messages.user_id: SET NULL
            cur.execute("""
                DO $$
                DECLARE cname TEXT;
                BEGIN
                    SELECT conname INTO cname FROM pg_constraint
                    WHERE conrelid = 'messages'::regclass AND contype = 'f'
                      AND confrelid = 'users'::regclass
                      AND pg_get_constraintdef(oid) LIKE '%user_id%';
                    IF cname IS NOT NULL THEN
                        EXECUTE 'ALTER TABLE messages DROP CONSTRAINT ' || quote_ident(cname);
                    END IF;
                END $$;
            """)
            cur.execute("""
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = 'messages'::regclass AND contype = 'f'
                          AND confrelid = 'users'::regclass
                          AND pg_get_constraintdef(oid) LIKE '%ON DELETE SET NULL%'
                    ) THEN
                        ALTER TABLE messages
                        ADD CONSTRAINT messages_user_id_fkey
                        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL;
                    END IF;
                END $$;
            """)
            cur.execute("ALTER TABLE messages ALTER COLUMN user_id DROP NOT NULL;")
            # messages.deleted_by: SET NULL (fixes the wipe/delete-account 500)
            cur.execute("""
                DO $$
                DECLARE cname TEXT;
                BEGIN
                    SELECT conname INTO cname FROM pg_constraint
                    WHERE conrelid = 'messages'::regclass AND contype = 'f'
                      AND pg_get_constraintdef(oid) LIKE '%deleted_by%';
                    IF cname IS NOT NULL THEN
                        EXECUTE 'ALTER TABLE messages DROP CONSTRAINT ' || quote_ident(cname);
                    END IF;
                END $$;
            """)
            cur.execute("""
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = 'messages'::regclass AND contype = 'f'
                          AND pg_get_constraintdef(oid) LIKE '%deleted_by%'
                          AND pg_get_constraintdef(oid) LIKE '%ON DELETE SET NULL%'
                    ) THEN
                        ALTER TABLE messages
                        ADD CONSTRAINT messages_deleted_by_fkey
                        FOREIGN KEY (deleted_by) REFERENCES users(id) ON DELETE SET NULL;
                    END IF;
                END $$;
            """)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        put_conn(conn)
