import os, logging, re, hashlib, random, secrets, socket, sqlite3, smtplib, json, time, threading, urllib.request, urllib.error
import click
from dotenv import load_dotenv

load_dotenv()
from email.message import EmailMessage
from datetime import datetime, timedelta
from functools import wraps

from flask import Flask, render_template, request, redirect, url_for, session, flash, abort, send_file, g, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from urllib.parse import urlparse, quote
from io import BytesIO

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("SQLITE_PATH") or os.path.join(BASE, "indian_physios.db")
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
IS_PRODUCTION = os.environ.get("FLASK_ENV", "").lower() == "production" or bool(os.environ.get("RENDER"))
PORT = int(os.environ.get("PORT", "5050"))
APP_BASE_URL = os.environ.get("APP_BASE_URL", "").rstrip("/")
UPLOAD_DIR = os.path.join(BASE, "static", "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}
MAX_UPLOAD_BYTES = 2 * 1024 * 1024

app = Flask(__name__)
app.logger.setLevel(logging.INFO)
secret = os.environ.get("SECRET_KEY")
if IS_PRODUCTION and (not secret or len(secret) < 32):
    raise RuntimeError("SECRET_KEY must be set to a random value of at least 32 characters in production.")
app.secret_key = secret or "local-only-change-me"
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_PRODUCTION,
    MAX_CONTENT_LENGTH=5 * 1024 * 1024,
    # Static files without a ?v= version (for example images named inside style.css) are cached for a day.
    SEND_FILE_MAX_AGE_DEFAULT=86400,
)

# Optional PostgreSQL support for production hosting. Local development remains SQLite.
try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.errors import UniqueViolation, IntegrityError as PGIntegrityError
except ImportError:
    psycopg = None
    dict_row = None
    UniqueViolation = PGIntegrityError = ()
try:
    from psycopg_pool import ConnectionPool, PoolTimeout, PoolClosed
except ImportError:
    ConnectionPool = None
    PoolTimeout = PoolClosed = ()

# A query that never gets an answer must not hold its connection forever.
# Supabase's pooler can keep a connection's network link alive after the database side of it has
# gone, so TCP keepalives never notice, and the request that sent the query waits for ever. Each
# such request kept a pooled connection checked out until the pool was empty, and from then on
# every page waited 10 seconds for a connection and then opened a slow direct one.
# The watchdog below cuts the network link of any query that takes longer than DB_QUERY_TIMEOUT
# seconds. The query then fails at once, and the pool replaces the broken connection.
def _env_seconds(name, default):
    try: return float(os.environ.get(name, default))
    except ValueError: return float(default)

DB_QUERY_TIMEOUT = _env_seconds("DB_QUERY_TIMEOUT", "20")

def _cut_connection(conn):
    """Shut the connection's socket down, so a thread blocked waiting on it gets an error at once."""
    try:
        sock = socket.socket(fileno=os.dup(conn.fileno()))
    except Exception:
        return  # already closed
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    finally:
        sock.close()

class _QueryWatchdog:
    def __init__(self):
        self._lock = threading.Lock()
        self._calls = {}
        self._thread = None
        self.cut = 0
        self._tick = threading.Event()  # never set; waiting on it is just a sleep

    def run(self, conn, fn, *args):
        if DB_QUERY_TIMEOUT <= 0:
            return fn(*args)
        key = object()
        with self._lock:
            self._calls[key] = (time.monotonic() + DB_QUERY_TIMEOUT, conn)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._watch, name="db-query-watchdog", daemon=True)
                self._thread.start()
        try:
            return fn(*args)
        finally:
            with self._lock:
                self._calls.pop(key, None)

    def _watch(self):
        while True:
            self._tick.wait(min(1.0, max(0.05, DB_QUERY_TIMEOUT / 4)))
            now, cut_any = time.monotonic(), False
            # Cut while holding the lock, so a query that finishes now can't hand its connection
            # back to the pool before the cut and have someone else's query broken by it.
            with self._lock:
                for key, (deadline, conn) in list(self._calls.items()):
                    if deadline <= now:
                        del self._calls[key]
                        self.cut += 1
                        cut_any = True
                        app.logger.error("Database query took over %ss; dropping its connection so it can be replaced.", DB_QUERY_TIMEOUT)
                        _cut_connection(conn)
            if cut_any:
                # Whatever broke this connection has most likely broken the idle ones too: swap
                # them all for fresh connections now, rather than let each one hang a page.
                pool = _pg_pool
                if pool is not None and hasattr(pool, "drain"):
                    try: pool.drain()
                    except Exception: app.logger.exception("Could not refresh the database pool")

_query_watchdog = _QueryWatchdog()

class CursorAdapter:
    def __init__(self, cursor, postgres=False):
        self._cursor = cursor
        self.postgres = postgres
    def fetchone(self): return self._cursor.fetchone()
    def fetchall(self): return self._cursor.fetchall()
    @property
    def lastrowid(self):
        if not self.postgres:
            return self._cursor.lastrowid
        conn = self._cursor.connection
        row = _query_watchdog.run(conn, conn.execute, "SELECT LASTVAL() AS id").fetchone()
        return row["id"] if isinstance(row, dict) else row[0]

_READ_PREFIXES = ("SELECT", "WITH")

class DBAdapter:
    def __init__(self, conn, postgres=False, pool=None):
        self.conn, self.postgres, self.pool = conn, postgres, pool
        self.closed = False
    def _sql(self, sql):
        return sql.replace("?", "%s") if self.postgres else sql
    def _pg(self, sql, params=()):
        # Every PostgreSQL round trip goes through the watchdog, so none can hang for ever.
        return _query_watchdog.run(self.conn, self.conn.execute, sql, params)
    def _begin_for_write(self, sql):
        # Pooled connections run reads on their own (no BEGIN/ROLLBACK round trips to the far-away
        # database). A write opens a real transaction that lasts until commit() or rollback(),
        # exactly as before.
        if self.pool is not None and not sql.lstrip().upper().startswith(_READ_PREFIXES):
            if self.conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
                self._pg("BEGIN")
    def execute(self, sql, params=()):
        self._begin_for_write(sql)
        if self.postgres:
            # A read outside a transaction is safe to repeat. If its pooled connection turned out
            # to be dead, send it once more on a fresh connection instead of failing the page.
            repeatable = (self.pool is not None and sql.lstrip().upper().startswith(_READ_PREFIXES)
                          and not self._in_transaction())
            try:
                return CursorAdapter(self._pg(self._sql(sql), params), True)
            except psycopg.OperationalError:
                if not repeatable or not self._swap_broken_connection():
                    raise
                return CursorAdapter(self._pg(self._sql(sql), params), True)
        return CursorAdapter(self.conn.execute(sql, params), False)
    def _swap_broken_connection(self):
        if not self.conn.broken and self.conn.pgconn.status == psycopg.pq.ConnStatus.OK:
            return False  # an ordinary error on a working connection: don't repeat it
        try: self.pool.putconn(self.conn)  # the pool throws a broken connection away and opens a new one
        except Exception: pass
        try:
            self.conn = self.pool.getconn()
        except (PoolTimeout, PoolClosed):  # drained, or replaced by another request meanwhile
            self.conn, self.pool = _direct_connection(), None
        return True
    def executescript(self, script):
        if self.postgres:
            for statement in [s.strip() for s in script.split(";") if s.strip()]:
                self._begin_for_write(statement)
                self._pg(statement)
        else:
            self.conn.executescript(script)
    def _in_transaction(self):
        return self.conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE
    def commit(self):
        if self.pool is not None:
            if self._in_transaction(): self._pg("COMMIT")
        elif self.postgres:
            _query_watchdog.run(self.conn, self.conn.commit)
        else:
            self.conn.commit()
        try: g.pop("_current_user", None)  # a write may have changed the signed-in user
        except RuntimeError: pass
        _photo_meta.clear()  # ...or a photo, or who may see it (rare, so just forget them all)
    def rollback(self):
        if self.pool is not None:
            if self._in_transaction(): self._pg("ROLLBACK")
        elif self.postgres:
            _query_watchdog.run(self.conn, self.conn.rollback)
        else:
            self.conn.rollback()
    def close(self):
        if self.closed: return
        self.closed = True
        if self.pool is not None:
            # Anything left uncommitted is rolled back, as closing a connection did before.
            try: self.rollback()
            except Exception: pass
            _last_used[id(self.conn)] = time.monotonic()
            # A connection that broke (for example one the watchdog cut) is thrown away by the
            # pool and replaced; a working one is reused.
            self.pool.putconn(self.conn)
        else:
            try: self.conn.close()
            except Exception: pass


# The database (Supabase, Mumbai) is far from the web server (Render, Virginia): each round trip
# takes about 0.2 s and opening a connection takes about a second. So keep a few connections
# open, reuse them, and avoid round trips that do no work.
_pg_pool = None
_pg_pool_pid = None  # the process that opened _pg_pool (see _postgres_pool)
_last_used = {}
_photo_meta = {}  # see profile_media

def _check_connection(conn):
    # Skip the health-check round trip for a connection that was used in the last 30 seconds.
    if time.monotonic() - _last_used.get(id(conn), 0) < 30:
        return
    _query_watchdog.run(conn, ConnectionPool.check_connection, conn)

def _configure_connection(conn):
    conn.autocommit = True

# Without these, a connection whose network link silently dies (common after the site sits idle
# for an hour or two) makes the next query, health check or reconnect wait forever. The stuck
# connections are never returned, the pool runs dry and every page fails with PoolTimeout.
# These make libpq give up on a dead link within about half a minute instead.
_PG_CONNECT_KWARGS = {
    "connect_timeout": 10,
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
    "tcp_user_timeout": 30000,  # milliseconds
}

def _postgres_url():
    return DATABASE_URL.replace("postgres://", "postgresql://", 1)

# Root cause of the Dec 16-17 stalls: Render starts gunicorn with GUNICORN_CMD_ARGS="--preload",
# so app.py is imported in gunicorn's master process and the web worker is then forked from it.
# A fork copies the pool and its open connections, but not the pool's background threads, and
# only those threads open, replace or add connections. So the worker's pool could only ever use
# the connections it was born with: each one that broke or reached max_lifetime was never
# replaced, and once they were all gone every request waited for nothing. A pool therefore
# belongs to the process that opened it; any other process opens its own.
def _postgres_pool():
    global _pg_pool, _pg_pool_pid
    if _pg_pool is not None and _pg_pool_pid != os.getpid():
        # Inherited from the parent process: its threads did not survive the fork. Leave its
        # connections alone (they are shared with the parent) and start a pool of our own.
        _pg_pool = None
    if _pg_pool is None:
        _pg_pool_pid = os.getpid()
        _pg_pool = ConnectionPool(
            _postgres_url(),
            # Opening a connection to Mumbai takes over a second, and the pool opens them one at a
            # time, so keep a few warm. A page can hold two connections at once (for example the
            # page and its header badges), so with 8 threads up to 16 can be in use together.
            min_size=int(os.environ.get("DB_POOL_MIN", "4")),
            max_size=int(os.environ.get("DB_POOL_MAX", "16")),
            # Keepalives and the query watchdog catch dead connections, so idle ones can stay
            # open for a while instead of being closed and slowly reopened after every quiet spell.
            max_idle=600,
            max_lifetime=1800,
            timeout=_env_seconds("DB_POOL_TIMEOUT", "3"),
            num_workers=3,
            # prepare_threshold=None: Supabase's transaction pooler does not support prepared statements.
            kwargs={"row_factory": dict_row, "prepare_threshold": None, **_PG_CONNECT_KWARGS},
            configure=_configure_connection,
            check=_check_connection,
            open=True,
        )
    return _pg_pool

# Dec 16: twice the pool got stuck for good (no free connections, and it stopped opening new
# ones), so from then on every database call waited the full pool timeout and then opened a slow
# direct connection. A page needs several calls, so pages took 5-15 seconds and profile photos
# often 10+. When the pool keeps timing out like that, throw it away and start a fresh one.
POOL_RESET_AFTER = int(os.environ.get("DB_POOL_RESET_AFTER", "3"))
_pool_timeouts = 0
_pool_health_lock = threading.Lock()

def _note_pool_success(pool):
    global _pool_timeouts
    if _pool_timeouts:
        with _pool_health_lock:
            if pool is _pg_pool: _pool_timeouts = 0

def _note_pool_timeout(pool):
    global _pool_timeouts, _pg_pool
    with _pool_health_lock:
        if pool is not _pg_pool:
            return  # already replaced by another request
        _pool_timeouts += 1
        if _pool_timeouts < POOL_RESET_AFTER:
            return
        _pool_timeouts = 0
        _pg_pool = None  # the next db() call opens a fresh pool
    app.logger.error("Database pool stuck after %s timeouts in a row; replacing it with a new pool.", POOL_RESET_AFTER)
    def close_old():
        # Connections still checked out from the old pool are closed when they are handed back.
        try: pool.close(timeout=2)
        except Exception: app.logger.exception("Could not close the old database pool")
    threading.Thread(target=close_old, name="db-pool-close", daemon=True).start()

def _direct_connection():
    # A plain connection outside the pool, as the site used before the pool was added.
    return psycopg.connect(_postgres_url(), row_factory=dict_row, prepare_threshold=None, **_PG_CONNECT_KWARGS)

def _track(adapter):
    # Connections a request forgets to close are returned when the request ends.
    try:
        g.setdefault("_db_handles", []).append(adapter)
    except RuntimeError:
        pass  # outside a request (start-up)
    return adapter

# True while app.py is being imported. Start-up work then uses plain connections, because on
# Render the import runs in gunicorn's master process, and a pool opened there is useless to the
# forked web worker (see _postgres_pool).
_starting_up = True

def db():
    if DATABASE_URL:
        if psycopg is None:
            raise RuntimeError("PostgreSQL is configured but psycopg is not installed.")
        if ConnectionPool is not None and not _starting_up:
            pool = _postgres_pool()
            try:
                conn = pool.getconn()
            except PoolClosed:
                # Another request just replaced this pool while we waited on it: not an error for
                # this visitor (it used to show them a 500 page). Serve them directly.
                pass
            except PoolTimeout:
                # Never let a drained pool take the whole site down: log what the pool looks like,
                # then serve this request with its own connection.
                app.logger.error("Database pool exhausted, using a direct connection. Pool stats: %s", pool.get_stats())
                _note_pool_timeout(pool)
            else:
                _note_pool_success(pool)
                return _track(DBAdapter(conn, True, pool))
        return _track(DBAdapter(_direct_connection(), True))
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return DBAdapter(c, False)


# Columns added to jobs after launch (all optional text, so old posts keep working).
JOB_EXTRA_COLUMNS = ("state", "salary", "contact_phone", "contact_email")

def init_db():
    c = db()
    if c.postgres:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users (id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, phone TEXT, qualification TEXT, specialization TEXT, state TEXT, city TEXT, pincode TEXT, registration_no TEXT, verified_email INTEGER DEFAULT 0, verified_physio INTEGER DEFAULT 0, disabled INTEGER DEFAULT 0, photo TEXT, photo_data BYTEA, photo_mime TEXT, bio TEXT, clinic TEXT, experience TEXT, education TEXT, website TEXT, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS verification_tokens (id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL, token TEXT UNIQUE NOT NULL, expires_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS password_reset_tokens (id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL, token TEXT UNIQUE NOT NULL, expires_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS connections (id BIGSERIAL PRIMARY KEY, requester_id BIGINT NOT NULL, receiver_id BIGINT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL, UNIQUE(requester_id, receiver_id));
        CREATE TABLE IF NOT EXISTS posts (id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS jobs (id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL, title TEXT NOT NULL, organization TEXT NOT NULL, city TEXT NOT NULL, description TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS home_visits (id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL, location TEXT NOT NULL, diagnosis TEXT NOT NULL, physio_need TEXT NOT NULL, details TEXT NOT NULL, pincode TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS notifications (id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL, home_visit_id BIGINT, title TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL, read_at TEXT);
        CREATE TABLE IF NOT EXISTS events (id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL, title TEXT NOT NULL, location TEXT NOT NULL, event_date TEXT NOT NULL, description TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS messages (id BIGSERIAL PRIMARY KEY, sender_id BIGINT NOT NULL, receiver_id BIGINT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL, read_at TEXT); CREATE TABLE IF NOT EXISTS patient_inquiries (id BIGSERIAL PRIMARY KEY, physio_id BIGINT NOT NULL, patient_name TEXT NOT NULL, patient_email TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL, read_at TEXT);
        CREATE TABLE IF NOT EXISTS admin_audit_log (id BIGSERIAL PRIMARY KEY, admin_user_id BIGINT NOT NULL, action TEXT NOT NULL, target_user_id BIGINT, details TEXT, created_at TEXT NOT NULL);
        """)
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'user'")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS graduation_year INTEGER")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS mpt_year INTEGER")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS birth_year INTEGER")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS feature_on_home INTEGER NOT NULL DEFAULT 0")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS email_digest INTEGER NOT NULL DEFAULT 1")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS digest_sent_at TEXT")
        for col in JOB_EXTRA_COLUMNS:
            c.execute(f"ALTER TABLE jobs ADD COLUMN IF NOT EXISTS {col} TEXT")
    else:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, phone TEXT, qualification TEXT, specialization TEXT, state TEXT, city TEXT, pincode TEXT, registration_no TEXT, verified_email INTEGER DEFAULT 0, verified_physio INTEGER DEFAULT 0, disabled INTEGER DEFAULT 0, photo TEXT, photo_data BLOB, photo_mime TEXT, bio TEXT, clinic TEXT, experience TEXT, education TEXT, website TEXT, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS verification_tokens (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, token TEXT UNIQUE NOT NULL, expires_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS password_reset_tokens (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, token TEXT UNIQUE NOT NULL, expires_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS connections (id INTEGER PRIMARY KEY AUTOINCREMENT, requester_id INTEGER NOT NULL, receiver_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL, UNIQUE(requester_id, receiver_id));
        CREATE TABLE IF NOT EXISTS posts (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, title TEXT NOT NULL, organization TEXT NOT NULL, city TEXT NOT NULL, description TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS home_visits (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, location TEXT NOT NULL, diagnosis TEXT NOT NULL, physio_need TEXT NOT NULL, details TEXT NOT NULL, pincode TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS notifications (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, home_visit_id INTEGER, title TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL, read_at TEXT);
        CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, title TEXT NOT NULL, location TEXT NOT NULL, event_date TEXT NOT NULL, description TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, sender_id INTEGER NOT NULL, receiver_id INTEGER NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL, read_at TEXT); CREATE TABLE IF NOT EXISTS patient_inquiries (id INTEGER PRIMARY KEY AUTOINCREMENT, physio_id INTEGER NOT NULL, patient_name TEXT NOT NULL, patient_email TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL, read_at TEXT);
        CREATE TABLE IF NOT EXISTS admin_audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, admin_user_id INTEGER NOT NULL, action TEXT NOT NULL, target_user_id INTEGER, details TEXT, created_at TEXT NOT NULL);
        """)
        cols = {r["name"] for r in c.execute("PRAGMA table_info(users)").fetchall()}
        if "role" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'")

        for col, definition in [("bio","TEXT"),("clinic","TEXT"),("experience","TEXT"),("education","TEXT"),("website","TEXT"),("photo","TEXT"),("photo_data","BLOB"),("photo_mime","TEXT"),("pincode","TEXT"),("disabled","INTEGER DEFAULT 0"),("graduation_year","INTEGER"),("feature_on_home","INTEGER NOT NULL DEFAULT 0"),("mpt_year","INTEGER"),("birth_year","INTEGER"),("email_digest","INTEGER NOT NULL DEFAULT 1"),("digest_sent_at","TEXT")]:
            if col not in cols: c.execute(f"ALTER TABLE users ADD COLUMN {col} {definition}")
        hv_cols = {r["name"] for r in c.execute("PRAGMA table_info(home_visits)").fetchall()}
        if "pincode" not in hv_cols: c.execute("ALTER TABLE home_visits ADD COLUMN pincode TEXT NOT NULL DEFAULT ''")
        job_cols = {r["name"] for r in c.execute("PRAGMA table_info(jobs)").fetchall()}
        for col in JOB_EXTRA_COLUMNS:
            if col not in job_cols: c.execute(f"ALTER TABLE jobs ADD COLUMN {col} TEXT")
    if c.postgres:
        c.execute("""CREATE TABLE IF NOT EXISTS admin_invitations (
            id BIGSERIAL PRIMARY KEY, email TEXT NOT NULL, role TEXT NOT NULL,
            token_hash TEXT UNIQUE NOT NULL, invited_by BIGINT NOT NULL,
            expires_at TEXT NOT NULL, used_at TEXT, created_at TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS content_reports (
            id BIGSERIAL PRIMARY KEY, reporter_id BIGINT NOT NULL,
            content_type TEXT NOT NULL, content_id BIGINT NOT NULL,
            reason TEXT NOT NULL, details TEXT, status TEXT NOT NULL DEFAULT 'pending',
            reviewed_by BIGINT, created_at TEXT NOT NULL, reviewed_at TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS content_moderation (
            id BIGSERIAL PRIMARY KEY, content_type TEXT NOT NULL, content_id BIGINT NOT NULL,
            status TEXT NOT NULL DEFAULT 'visible', reason TEXT, action_by BIGINT,
            updated_at TEXT NOT NULL, UNIQUE(content_type, content_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS push_subscriptions (
            id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL, endpoint TEXT UNIQUE NOT NULL,
            p256dh TEXT NOT NULL, auth TEXT NOT NULL, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1)""")
        c.execute("""CREATE TABLE IF NOT EXISTS moderation_actions (
            id BIGSERIAL PRIMARY KEY, report_id BIGINT, actor_id BIGINT NOT NULL,
            content_type TEXT NOT NULL, content_id BIGINT NOT NULL,
            action TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL)""")
    else:
        c.execute("""CREATE TABLE IF NOT EXISTS admin_invitations (
            id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL, role TEXT NOT NULL,
            token_hash TEXT UNIQUE NOT NULL, invited_by INTEGER NOT NULL,
            expires_at TEXT NOT NULL, used_at TEXT, created_at TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS content_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT, reporter_id INTEGER NOT NULL,
            content_type TEXT NOT NULL, content_id INTEGER NOT NULL,
            reason TEXT NOT NULL, details TEXT, status TEXT NOT NULL DEFAULT 'pending',
            reviewed_by INTEGER, created_at TEXT NOT NULL, reviewed_at TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS content_moderation (
            id INTEGER PRIMARY KEY AUTOINCREMENT, content_type TEXT NOT NULL, content_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'visible', reason TEXT, action_by INTEGER,
            updated_at TEXT NOT NULL, UNIQUE(content_type, content_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS push_subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, endpoint TEXT UNIQUE NOT NULL,
            p256dh TEXT NOT NULL, auth TEXT NOT NULL, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1)""")
        c.execute("""CREATE TABLE IF NOT EXISTS moderation_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, report_id INTEGER, actor_id INTEGER NOT NULL,
            content_type TEXT NOT NULL, content_id INTEGER NOT NULL,
            action TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL)""")

    c.commit(); c.close()
    sync_existing_photos()
    sync_all_verified_badges()


def sync_existing_photos():
    # Import existing local profile images into the database so production restarts do not depend on local disk.
    c = db()
    try:
        rows = c.execute("SELECT id, photo, photo_data FROM users WHERE photo IS NOT NULL AND photo <> ''").fetchall()
        for u in rows:
            if u["photo_data"]: continue
            path = os.path.join(UPLOAD_DIR, secure_filename(u["photo"]))
            if os.path.isfile(path) and os.path.getsize(path) <= MAX_UPLOAD_BYTES:
                with open(path, "rb") as f: data = f.read()
                ext = u["photo"].rsplit(".",1)[-1].lower()
                mime = {"jpg":"image/jpeg","jpeg":"image/jpeg","png":"image/png","webp":"image/webp"}.get(ext,"application/octet-stream")
                c.execute("UPDATE users SET photo_data=?, photo_mime=? WHERE id=?", (data,mime,u["id"]))
        c.commit()
    finally: c.close()


def now(): return datetime.utcnow().isoformat(timespec="seconds")
def make_token(): return secrets.token_urlsafe(32)
def valid_pincode(v): return bool(re.fullmatch(r"[0-9]{6}", v or ""))
def safe_website(value):
    # Only plain http(s) links may be saved or rendered; blocks javascript:, data: and similar.
    value = (value or "").strip()
    if not value:
        return ""
    if "://" not in value and not value.lower().startswith(("javascript:", "data:", "vbscript:")):
        value = "https://" + value
    parsed = urlparse(value)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or any(ch in value for ch in "\"<> "):
        return ""
    return value[:300]

INDIAN_STATES = ["Andaman and Nicobar Islands","Andhra Pradesh","Arunachal Pradesh","Assam","Bihar","Chandigarh","Chhattisgarh","Dadra and Nagar Haveli and Daman and Diu","Delhi","Goa","Gujarat","Haryana","Himachal Pradesh","Jammu and Kashmir","Jharkhand","Karnataka","Kerala","Ladakh","Lakshadweep","Madhya Pradesh","Maharashtra","Manipur","Meghalaya","Mizoram","Nagaland","Odisha","Puducherry","Punjab","Rajasthan","Sikkim","Tamil Nadu","Telangana","Tripura","Uttar Pradesh","Uttarakhand","West Bengal"]
STATE_ALIASES = {"gujrat":"Gujarat","gujarath":"Gujarat","maharastra":"Maharashtra","orissa":"Odisha","pondicherry":"Puducherry","new delhi":"Delhi","nct of delhi":"Delhi","uttaranchal":"Uttarakhand","tamilnadu":"Tamil Nadu","up":"Uttar Pradesh","mp":"Madhya Pradesh","wb":"West Bengal","j&k":"Jammu and Kashmir"}

def clean_text(value, limit=120):
    return re.sub(r"\s+", " ", (value or "")).strip()[:limit]

def normalize_state(value):
    v = clean_text(value)
    key = v.lower()
    for st in INDIAN_STATES:
        if st.lower() == key:
            return st
    return STATE_ALIASES.get(key, v)

def allowed_file(filename): return "." in filename and filename.rsplit(".",1)[1].lower() in ALLOWED_EXTENSIONS

PHOTO_MIMES = {"jpg":"image/jpeg","jpeg":"image/jpeg","png":"image/png","webp":"image/webp"}

def read_photo_upload(uploaded):
    """Returns (data, mime, ext, error). data is None when nothing was uploaded."""
    if not uploaded or not uploaded.filename: return None, None, None, None
    if not allowed_file(uploaded.filename): return None, None, None, "Profile photo must be PNG, JPG, JPEG or WEBP."
    data=uploaded.read()
    if not data: return None, None, None, "Please choose a profile photo."
    if len(data)>MAX_UPLOAD_BYTES: return None, None, None, "Profile photo must be 2 MB or smaller."
    ext=uploaded.filename.rsplit(".",1)[1].lower()
    return data, PHOTO_MIMES[ext], ext, None

def parse_graduation_year(value):
    """A BPT graduation year between 1960 and this year, or None."""
    v=(value or "").strip()
    if not re.fullmatch(r"\d{4}", v): return None
    y=int(v)
    return y if 1960 <= y <= datetime.utcnow().year else None

def parse_birth_year(value):
    """A birth year for someone aged 18 to 90, or None."""
    v=(value or "").strip()
    if not re.fullmatch(r"\d{4}", v): return None
    y=int(v); this_year=datetime.utcnow().year
    return y if this_year-90 <= y <= this_year-18 else None

def read_year_fields(form, required_birth_year=False):
    """Validates graduation_year, mpt_year and birth_year from a form. Returns (values dict, error message or None)."""
    grad_raw=form.get("graduation_year","").strip(); mpt_raw=form.get("mpt_year","").strip(); birth_raw=form.get("birth_year","").strip()
    grad=parse_graduation_year(grad_raw); mpt=parse_graduation_year(mpt_raw); birth=parse_birth_year(birth_raw)
    if grad_raw and grad is None: return None, "Please enter a valid BPT passing year, for example 2018."
    if mpt_raw and mpt is None: return None, "Please enter a valid MPT passing year, for example 2021."
    if mpt and grad and mpt < grad: return None, "Your MPT passing year can't be before your BPT passing year."
    if (birth_raw or required_birth_year) and birth is None: return None, "Please enter your birth year, for example 1992."
    return {"graduation_year":grad,"mpt_year":mpt,"birth_year":birth}, None

def degree_rank(qualification):
    """2 = MPT (master's), 1 = BPT, 0 = anything else. Used to order Top Physios."""
    q=re.sub(r"[\s.]", "", (qualification or "")).upper()
    if "MPT" in q or "MASTER" in q: return 2
    if "BPT" in q or "BACHELOR" in q: return 1
    return 0

def years_after_graduation(user):
    """Years of experience after graduation: from graduation_year, else the first number in the free-text experience field."""
    y=user["graduation_year"] if "graduation_year" in user.keys() else None
    if y:
        try: return max(0, datetime.utcnow().year-int(y))
        except (TypeError, ValueError): pass
    m=re.search(r"\d+", user["experience"] or "")
    return int(m.group()) if m else None

def featured_missing(user):
    """What a physio still needs before they can be shown in Top Physios on the homepage."""
    missing=[]
    if not (user["photo"] or "").strip(): missing.append("a profile photo")
    if not (user["specialization"] or "").strip(): missing.append("your specialization")
    if not (user["city"] or "").strip(): missing.append("your city")
    if years_after_graduation(user) is None: missing.append("the year you passed BPT")
    return missing

# Profile completion bar on the dashboard. Each item is (field id on the edit page, label, check).
PROFILE_CHECKLIST = (
    ("photo", "Profile photo", lambda u: (u["photo"] or "").strip()),
    ("qualification", "Highest qualification (MPT, BPT...)", lambda u: (u["qualification"] or "").strip()),
    ("specialization", "Specialization", lambda u: (u["specialization"] or "").strip()),
    ("experience", "Experience", lambda u: (u["experience"] or "").strip()),
    ("graduation_year", "Year you passed BPT", lambda u: u["graduation_year"]),
    ("birth_year", "Birth year (only your age is shown)", lambda u: u["birth_year"]),
    ("city", "City", lambda u: (u["city"] or "").strip()),
    ("clinic", "Clinic or workplace", lambda u: (u["clinic"] or "").strip()),
    ("bio", "Professional bio", lambda u: (u["bio"] or "").strip()),
    ("phone", "Phone number", lambda u: (u["phone"] or "").strip()),
    ("state", "State", lambda u: (u["state"] or "").strip()),
)

def profile_completion(user):
    """Percent complete plus the items still missing, for the dashboard progress bar."""
    keys=set(user.keys())
    missing=[{"field":f,"label":label} for f,label,check in PROFILE_CHECKLIST if f not in keys or not check(user)]
    total=len(PROFILE_CHECKLIST)
    return {"percent":round(100*(total-len(missing))/total),"done":total-len(missing),"total":total,"missing":missing}

# Verified badge (Nij, Dec 15 2026): granted automatically once a physio has verified their email
# and filled in every item of the dashboard profile checklist (PROFILE_CHECKLIST) plus name and PIN code. verified_physio values:
#   0 = not verified, 1 = verified by an admin (never removed automatically), 2 = verified automatically.
VERIFIED_BY_ADMIN = 1
VERIFIED_AUTO = 2
def verification_missing(user):
    """Labels of profile details still needed for the Verified badge: the dashboard checklist, plus name and PIN code."""
    missing=[item["label"] for item in profile_completion(user)["missing"]]
    keys=set(user.keys())
    for field,label in (("name","Full name"),("pincode","PIN code")):
        if field not in keys or not str(user[field] or "").strip(): missing.append(label)
    return missing

def verified_badge_value(user):
    if (user["verified_physio"] or 0) == VERIFIED_BY_ADMIN:
        return VERIFIED_BY_ADMIN
    return VERIFIED_AUTO if user["verified_email"] and not verification_missing(user) else 0

def sync_verified_badge(user_id):
    """Grant or remove the automatic Verified badge for one user. Returns the stored value."""
    c = db()
    try:
        u = c.execute(f"SELECT {USER_COLUMNS} FROM users WHERE id=?", (user_id,)).fetchone()
        if not u: return 0
        value = verified_badge_value(u)
        if (u["verified_physio"] or 0) != value:
            c.execute("UPDATE users SET verified_physio=? WHERE id=?", (value, user_id)); c.commit()
        return value
    finally:
        c.close()

def sync_all_verified_badges():
    """Bring every account's automatic badge up to date (runs at start-up; admin-verified accounts are untouched)."""
    c = db()
    try:
        rows = c.execute(f"SELECT {USER_COLUMNS} FROM users WHERE COALESCE(verified_physio,0)<>?", (VERIFIED_BY_ADMIN,)).fetchall()
        changed = 0
        for u in rows:
            value = verified_badge_value(u)
            if (u["verified_physio"] or 0) != value:
                c.execute("UPDATE users SET verified_physio=? WHERE id=?", (value, u["id"])); changed += 1
        if changed: c.commit()
    finally:
        c.close()

TOP_PHYSIOS_LIMIT = 12
# Profiles created before Top Physios launched are featured with just a photo (Nij's exception, Dec 15 2026).
# New sign-ups must opt in and have a complete profile.
TOP_PHYSIOS_LAUNCH = "2026-12-15T14:31:00"

def is_legacy_profile(user):
    return (user["created_at"] or "") < TOP_PHYSIOS_LAUNCH

# Lightweight rate limiting suitable for the free single-instance launch.
_rate = {}
def client_ip():
    # Render sits behind Cloudflare, so request.remote_addr is always the local proxy (127.0.0.1).
    # Cloudflare overwrites CF-Connecting-IP on every request, so clients cannot spoof it.
    # X-Forwarded-For is only a fallback: Render appends to it, so its first entry can be spoofed.
    if IS_PRODUCTION or os.environ.get("TRUST_PROXY_HEADERS"):
        cf = request.headers.get("CF-Connecting-IP", "").strip()
        if cf:
            return cf
        xff = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
        if xff:
            return xff[0]
    return request.remote_addr or "unknown"

def rate_limit(key, limit, window):
    current = datetime.utcnow().timestamp(); bucket = _rate.get(key, [])
    bucket = [t for t in bucket if current - t < window]
    if len(bucket) >= limit: return False
    bucket.append(current); _rate[key] = bucket
    return True


def csrf_value():
    if "csrf" not in session: session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]

@app.before_request
def security_checks():
    # /cron/ endpoints are called by a scheduler with a secret token instead of a browser session.
    # /email/unsubscribe/ is authorised by its signed token, so mail apps can use one-click unsubscribe.
    if request.method == "POST" and not request.path.startswith(("/cron/", "/email/unsubscribe/")):
        token = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
        expected = session.get("csrf", "")
        if not token or not secrets.compare_digest(token, expected):
            abort(400, "Invalid security token. Please refresh the page and try again.")
        if request.content_length and request.content_length > 3 * 1024 * 1024:
            abort(413)

@app.teardown_appcontext
def release_db_handles(exc):
    for adapter in g.pop("_db_handles", []):
        try: adapter.close()
        except Exception: pass

_static_versions = {}

@app.url_defaults
def static_version(endpoint, values):
    # Add ?v=<content hash> to static URLs so browsers can cache them for a year and still get changes at once.
    # A hash, not the file time: every deploy gives every file a new time, which made phones download
    # the stylesheet and all the images again after each deploy even when nothing in them changed.
    if endpoint == "static" and "filename" in values and "v" not in values:
        name = values["filename"]
        if name not in _static_versions:
            try:
                with open(os.path.join(app.static_folder, name), "rb") as fh:
                    _static_versions[name] = hashlib.sha1(fh.read()).hexdigest()[:10]
            except OSError: _static_versions[name] = ""
        if _static_versions[name]: values["v"] = _static_versions[name]

@app.after_request
def security_headers(response):
    if request.endpoint == "static" and request.args.get("v") and response.status_code in (200, 304):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'self'; "
        "form-action 'self'; frame-ancestors 'self'"
    )
    if IS_PRODUCTION:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response

app.add_template_filter(safe_website, "safe_url")


def initials(name):
    """Two-letter initials for avatars, skipping titles like "Dr."."""
    words = [w for w in str(name or "").replace(".", " ").split() if w.lower() not in ("dr", "mr", "mrs", "ms", "prof")]
    return ("".join(w[0] for w in words[:2]) or "?").upper()


def _parse_when(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).strip().replace("Z", ""))
    except ValueError:
        return None


def nice_date(value, with_time=False):
    """15 Dec 2026 (or 15 Dec 2026, 09:14). Falls back to the raw value."""
    when = _parse_when(value)
    if not when:
        return value or ""
    text = f"{when.day} {when.strftime('%b %Y')}"
    return f"{text}, {when.strftime('%H:%M')}" if with_time else text


def time_ago(value):
    """Short relative time for feeds: "just now", "5 min ago", "3 days ago", else the date."""
    when = _parse_when(value)
    if not when:
        return value or ""
    seconds = (datetime.utcnow() - when).total_seconds()
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        hours = int(seconds // 3600)
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    if seconds < 7 * 86400:
        days = int(seconds // 86400)
        return f"{days} day{'s' if days != 1 else ''} ago"
    return nice_date(when)



# --- Sharing on WhatsApp ---------------------------------------------------
# Links shared outside the site must be absolute, so use APP_BASE_URL when it is set.
def public_base_url():
    # Render ends HTTPS before the app, so request.host_url says http://. Google should only ever see https.
    base = APP_BASE_URL or request.host_url.rstrip("/")
    if IS_PRODUCTION and base.startswith("http://"):
        base = "https://" + base[len("http://"):]
    return base

def site_url(endpoint, **values):
    return public_base_url() + url_for(endpoint, **values)

def whatsapp_url(text, number=""):
    # wa.me with no number opens WhatsApp's "choose a chat" screen with the text filled in;
    # with a number (digits incl. country code) it opens a chat with that person.
    return f"https://wa.me/{number}?text=" + quote(text, safe="")

def profile_share_text(user, own=False):
    link = site_url("public_physio", user_id=user["id"])
    if own:
        return f"Check out my physiotherapy profile on Indian Physios: {link}"
    place = f" in {user['city']}" if user["city"] else ""
    return f"Check out {user['name']}, physiotherapist{place}, on Indian Physios: {link}"

def invite_link(user):
    return site_url("register", ref=user["id"])

def invite_text(user):
    return ("Join me on Indian Physios, India's free community for physiotherapists. "
            f"Connect with colleagues, find jobs and get patient inquiries: {invite_link(user)}")

app.jinja_env.globals.update(site_url=site_url, whatsapp_url=whatsapp_url, profile_share_text=profile_share_text,
                             invite_link=invite_link, invite_text=invite_text)

app.add_template_filter(initials, "initials")
app.add_template_filter(nice_date, "nicedate")
app.add_template_filter(time_ago, "ago")

@app.context_processor
def inject():
    u=current_user(); unread=unread_notifications=0
    if u:
        c=db()
        # One round trip for all three badges.
        row=c.execute("""SELECT (SELECT COUNT(*) FROM messages WHERE receiver_id=? AND read_at IS NULL) AS m,
            (SELECT COUNT(*) FROM patient_inquiries WHERE physio_id=? AND read_at IS NULL) AS p,
            (SELECT COUNT(*) FROM notifications WHERE user_id=? AND read_at IS NULL) AS n""",(u["id"],u["id"],u["id"])).fetchone()
        c.close()
        unread=row["m"]+row["p"]; unread_notifications=row["n"]
    return {"current_user":u,"unread_messages":unread,"unread_notifications":unread_notifications,"csrf_token":csrf_value(),
            "push_public_key":vapid_public_key() if push_enabled() else ""}

def admin_email():
    return os.environ.get("ADMIN_EMAIL", "").strip().lower()

# Every users column except photo_data. Photos can be 2 MB and are only needed by the photo route.
USER_COLUMNS = ("id,name,email,password_hash,phone,qualification,specialization,state,city,pincode,registration_no,"
                "verified_email,verified_physio,disabled,photo,photo_mime,bio,clinic,experience,education,website,created_at,"
                "role,graduation_year,mpt_year,birth_year,feature_on_home,email_digest")
USER_COLUMNS_Q = ",".join("users." + col for col in USER_COLUMNS.split(","))

def current_user():
    uid=session.get("user_id")
    if not uid: return None
    # A page asks for the signed-in user several times; load it once per request.
    cached = g.get("_current_user")
    if cached is not None and cached[0] == uid:
        return dict(cached[1]) if cached[1] else None
    c=db(); u=c.execute(f"SELECT {USER_COLUMNS} FROM users WHERE id=?",(uid,)).fetchone(); c.close()
    if u:
        u = dict(u)
        # The owner account named by ADMIN_EMAIL is always treated as super admin, so the staff
        # pages work without anyone editing the role column by hand.
        if admin_email() and (u.get("email") or "").lower() == admin_email():
            u["role"] = "super_admin"
    g._current_user = (uid, u or None)
    return dict(u) if u else None

def is_admin():
    u = current_user()
    return bool(u and not u.get("disabled") and u.get("role") in ("super_admin", "admin"))

def require_admin():
    if not is_admin():
        abort(403)

def is_super_admin(u=None):
    """The super admin (the ADMIN_EMAIL owner account, or role super_admin) can open and message
    every physio profile without a connection."""
    u = current_user() if u is None else u
    return bool(u and not u.get("disabled") and u.get("role") == "super_admin")

def user_is_super_admin(user_id):
    c = db(); row = c.execute("SELECT email, role, disabled FROM users WHERE id=?", (user_id,)).fetchone(); c.close()
    if not row or row["disabled"]:
        return False
    return row["role"] == "super_admin" or bool(admin_email() and (row["email"] or "").lower() == admin_email())

def can_message(user, other_id):
    """Physios message each other once connected. The super admin can message anyone, and anyone
    can reply to a conversation with the super admin."""
    if not user or user["id"] == other_id:
        return False
    return is_super_admin(user) or are_connected(user["id"], other_id) or user_is_super_admin(other_id)

app.jinja_env.globals.update(is_super_admin=is_super_admin)

def phone_visible(owner, viewer=None):
    """A physio's phone number is shown to other signed-in physios only once an admin has verified
    that physio's profile (verified_physio == VERIFIED_BY_ADMIN, the "Verify Physio" button on
    /admin). The automatic badge for a complete profile does not count. Signed-in accounts always
    have a verified email, because login refuses unverified ones. Patients and public pages never
    see it."""
    viewer = current_user() if viewer is None else viewer
    if not owner or not viewer or viewer.get("disabled") or not viewer.get("verified_email"):
        return False
    if viewer["id"] == owner["id"] or is_super_admin(viewer):
        return bool((owner["phone"] or "").strip())
    return bool((owner["verified_physio"] or 0) == VERIFIED_BY_ADMIN and not owner["disabled"] and (owner["phone"] or "").strip())

def tel_link(phone):
    """tel: link with only digits and a leading +, so any spacing the physio typed still dials."""
    digits = re.sub(r"\D", "", phone or "")
    return "tel:" + ("+" if (phone or "").strip().startswith("+") else "") + digits

app.jinja_env.globals.update(phone_visible=phone_visible, tel_link=tel_link)

def require_login():
    u = current_user()
    if not u:
        return redirect(url_for("login"))
    if u["disabled"]:
        session.clear()
        flash("This account has been disabled. Please contact Indian Physios support.","error")
        return redirect(url_for("login"))
    return None

def audit_admin(action, target_user_id=None, details=""):
    admin_user = current_user()
    if not admin_user:
        return
    c = db()
    c.execute(
        "INSERT INTO admin_audit_log(admin_user_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?)",
        (admin_user["id"], action, target_user_id, details, now())
    )
    c.commit()
    c.close()

def send_email(to, subject, body, html=None, headers=None):
    # Prefer Brevo's HTTPS API in production. This works on Render Free,
    # where outbound SMTP ports are restricted.
    brevo_key = os.environ.get("BREVO_API_KEY", "").strip()
    brevo_from = os.environ.get("BREVO_FROM_EMAIL", "").strip()
    brevo_name = os.environ.get("BREVO_FROM_NAME", "Indian Physios").strip() or "Indian Physios"

    if brevo_key and brevo_from:
        payload = json.dumps({
            "sender": {"name": brevo_name, "email": brevo_from},
            "to": [{"email": to}],
            "subject": subject,
            "textContent": body,
            **({"htmlContent": html} if html else {}),
            **({"headers": headers} if headers else {}),
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.brevo.com/v3/smtp/email",
            data=payload,
            headers={
                "accept": "application/json",
                "api-key": brevo_key,
                "content-type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                if response.status >= 300:
                    raise RuntimeError(f"Brevo email request failed with HTTP {response.status}.")
                app.logger.info("Brevo accepted email %r (HTTP %s)", subject, response.status)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"Brevo email request failed with HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Could not reach Brevo: {exc.reason}") from exc
        return True

    # Keep SMTP support as a fallback for non-Render deployments.
    host=os.environ.get("SMTP_HOST"); port=int(os.environ.get("SMTP_PORT","587")); user=os.environ.get("SMTP_USERNAME"); password=os.environ.get("SMTP_PASSWORD"); sender=os.environ.get("SMTP_FROM") or user
    if all([host,user,password,sender]):
        msg=EmailMessage(); msg["From"]=sender; msg["To"]=to; msg["Subject"]=subject; msg.set_content(body)
        for key, value in (headers or {}).items(): msg[key]=value
        if html: msg.add_alternative(html, subtype="html")
        with smtplib.SMTP(host,port,timeout=20) as s:
            s.starttls(); s.login(user,password); s.send_message(msg)
        return True

    if IS_PRODUCTION:
        raise RuntimeError("Email is not configured. Set BREVO_API_KEY and BREVO_FROM_EMAIL.")
    print("\nEMAIL (development mode)\nTo:", to, "\nSubject:", subject, "\n", body, "\n")
    return False

def verification_link(token):
    base=APP_BASE_URL or url_for("verify_email", token=token, _external=True).rsplit("/verify/",1)[0]
    return f"{base}/verify/{token}"

@app.route("/")
def home():
    c=db(); counts=dict(c.execute("SELECT (SELECT COUNT(*) FROM users WHERE COALESCE(role,'user') NOT IN ('super_admin','admin','moderator') AND LOWER(email)<>?) AS physios,(SELECT COUNT(*) FROM jobs) AS jobs,(SELECT COUNT(*) FROM events) AS events,(SELECT COUNT(*) FROM home_visits) AS home_visits",(admin_email(),)).fetchone())
    # Top Physios: only physios who opted in (feature_on_home) and have a complete profile. Staff accounts are never listed.
    rows=c.execute("""SELECT users.id,users.name,users.qualification,users.specialization,users.experience,users.graduation_year,users.mpt_year,users.birth_year,
        users.city,users.state,users.verified_physio,users.photo,users.created_at FROM users
        LEFT JOIN content_moderation cm ON cm.content_type='profile' AND cm.content_id=users.id
        WHERE COALESCE(cm.status,'visible')='visible' AND users.verified_email=1 AND users.disabled=0
        AND COALESCE(users.role,'user') NOT IN ('super_admin','admin','moderator') AND LOWER(users.email)<>?
        AND users.feature_on_home=1 AND COALESCE(users.photo,'')<>''""",(admin_email(),)).fetchall()
    eligible=[]
    for r in rows:
        if not is_legacy_profile(r) and featured_missing(r): continue
        p=dict(r); p["degree_rank"]=degree_rank(r["qualification"]); p["years"]=years_after_graduation(r)
        p["degree"]={2:"MPT",1:"BPT"}.get(p["degree_rank"], clean_text(r["qualification"],20))
        this_year=datetime.utcnow().year
        # Card label: years since MPT for MPT physios who gave their MPT year, otherwise years since BPT.
        p["passed_label"]=None
        if p["degree_rank"]==2 and r["mpt_year"]: p["passed_label"]=f"{max(0,this_year-int(r['mpt_year']))} yrs since MPT"
        elif r["graduation_year"]: p["passed_label"]=f"{max(0,this_year-int(r['graduation_year']))} yrs since BPT"
        p["age"]=this_year-int(r["birth_year"]) if r["birth_year"] else None
        eligible.append(p)
    # Rotate: when more physios qualify than fit, pick a fresh random set on every visit so everyone gets exposure.
    if len(eligible)>TOP_PHYSIOS_LIMIT: eligible=random.sample(eligible,TOP_PHYSIOS_LIMIT)
    # Rank: MPT before BPT, then more years after graduation first; ties are shuffled so the order changes between visits.
    random.shuffle(eligible)
    featured=sorted(eligible,key=lambda p:(-p["degree_rank"],-(p["years"] or 0)))
    # Until any physio opts in to Top Physios, keep showing the earlier photo cards (physios with a photo).
    fallback=[]
    if not featured:
        fallback=c.execute("""SELECT users.id,users.name,users.specialization,users.experience,users.city,users.state,users.verified_physio FROM users
            LEFT JOIN content_moderation cm ON cm.content_type='profile' AND cm.content_id=users.id
            WHERE COALESCE(cm.status,'visible')='visible' AND users.verified_email=1 AND users.disabled=0
            AND COALESCE(users.role,'user') NOT IN ('super_admin','admin','moderator') AND LOWER(users.email)<>?
            AND COALESCE(users.photo,'')<>'' ORDER BY users.verified_physio DESC, users.id DESC LIMIT 3""",(admin_email(),)).fetchall()
    c.close(); return render_template("home.html",counts=counts,featured=featured,fallback=fallback)

@app.route("/register",methods=["GET","POST"])
def register():
    if request.method=="POST":
        if not rate_limit("register:"+client_ip(),5,3600): flash("Too many registration attempts. Please try again later.","error"); return redirect(url_for("register"))
        name=clean_text(request.form.get("name","")); email=request.form.get("email","").strip().lower(); password=request.form.get("password",""); pincode=request.form.get("pincode","").strip()
        if not name or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",email) or len(password)<10 or not valid_pincode(pincode): flash("Please provide a valid email, a password of at least 10 characters, and a valid 6-digit PIN code.","error"); return redirect(url_for("register"))
        photo_data,photo_mime,photo_ext,photo_error=read_photo_upload(request.files.get("photo"))
        if photo_error or not photo_data: flash(photo_error or "A profile photo is required to join.","error"); return redirect(url_for("register"))
        years,year_error=read_year_fields(request.form, required_birth_year=True)
        if year_error or years["graduation_year"] is None: flash(year_error or "Please enter the year you passed BPT, for example 2018.","error"); return redirect(url_for("register"))
        feature_on_home=1 if request.form.get("feature_on_home") else 0
        c=db()
        try:
            cur=c.execute("INSERT INTO users (name,email,password_hash,phone,qualification,specialization,state,city,pincode,graduation_year,mpt_year,birth_year,feature_on_home,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",(name,email,generate_password_hash(password,method="pbkdf2:sha256:600000"),clean_text(request.form.get("phone",""),30),clean_text(request.form.get("qualification","")),clean_text(request.form.get("specialization","")),normalize_state(request.form.get("state","")),clean_text(request.form.get("city","")),pincode,years["graduation_year"],years["mpt_year"],years["birth_year"],feature_on_home,now()))
            uid=cur.lastrowid
            c.execute("UPDATE users SET photo=?,photo_data=?,photo_mime=? WHERE id=?",(f"user_{uid}_{secrets.token_hex(8)}.{photo_ext}",photo_data,photo_mime,uid))
            token=make_token(); expires=(datetime.utcnow()+timedelta(hours=24)).isoformat(); c.execute("INSERT INTO verification_tokens(user_id,token,expires_at) VALUES(?,?,?)",(uid,token,expires)); c.commit()
        except (sqlite3.IntegrityError, UniqueViolation):
            c.rollback(); c.close(); flash("An account with this email already exists.","error"); return redirect(url_for("register"))
        c.close()
        link=verification_link(token)
        try: sent=send_email(email,"Verify your Indian Physios account",f"Welcome to Indian Physios, {name}!\n\nVerify your email by opening this link:\n{link}\n\nThis link expires in 24 hours.")
        except Exception as e: app.logger.exception(e); sent=False
        if sent: flash("Account created. Check your email (and the Spam folder) for the verification link.","success")
        elif IS_PRODUCTION: flash("Account created, but we couldn't send the verification email just now. Please try \"Resend verification email\" on the login page in a little while, or contact Indian Physios support.","error")
        else:
            flash("Account created. Email is not configured; the verification link was printed in the server log.","success"); print("VERIFICATION LINK:",link)
        return redirect(url_for("login"))
    inviter=None
    ref=request.args.get("ref","")
    if ref.isdigit():
        inviter=public_profile(int(ref))
    return render_template("register.html",inviter=inviter)

@app.route("/verify/<token>")
def verify_email(token):
    c=db(); row=c.execute("SELECT user_id,expires_at FROM verification_tokens WHERE token=?",(token,)).fetchone()
    if not row: c.close(); flash("Invalid or expired verification link.","error"); return redirect(url_for("login"))
    if datetime.fromisoformat(row["expires_at"]) < datetime.utcnow(): c.execute("DELETE FROM verification_tokens WHERE token=?",(token,)); c.commit(); c.close(); flash("This verification link has expired.","error"); return redirect(url_for("login"))
    c.execute("UPDATE users SET verified_email=1 WHERE id=?",(row["user_id"],)); c.execute("DELETE FROM verification_tokens WHERE token=?",(token,)); c.commit(); c.close()
    sync_verified_badge(row["user_id"]); flash("Email verified. You can now log in.","success"); return redirect(url_for("login"))

@app.route("/login",methods=["GET","POST"])
def login():
    if request.method=="POST":
        if not rate_limit("login:"+client_ip(),10,900): flash("Too many login attempts. Please wait 15 minutes and try again.","error"); return redirect(url_for("login"))
        email=request.form.get("email","").strip().lower(); password=request.form.get("password",""); c=db(); u=c.execute(f"SELECT {USER_COLUMNS} FROM users WHERE email=?",(email,)).fetchone(); c.close()
        if not u or not check_password_hash(u["password_hash"],password): flash("Invalid email or password.","error"); return redirect(url_for("login"))
        if not u["verified_email"]: flash("Please verify your email first. Didn't get the email? Use \"Resend verification email\" below.","error"); return redirect(url_for("login"))
        if u["disabled"]: flash("This account has been disabled. Please contact Indian Physios support.","error"); return redirect(url_for("login"))
        session.clear(); session["user_id"]=u["id"]; return redirect(url_for("profile",user_id=u["id"]))
    return render_template("login.html")

@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        if not rate_limit("forgot-password:" + client_ip(), 5, 3600):
            flash("Too many password reset requests. Please wait and try again later.", "error")
            return redirect(url_for("forgot_password"))

        email = request.form.get("email", "").strip().lower()

        if not email:
            flash("Please enter your email address.", "error")
            return redirect(url_for("forgot_password"))

        c = db()
        user = c.execute(
            "SELECT id, email, name FROM users WHERE email=?",
            (email,)
        ).fetchone()

        if user:
            c.execute(
                "DELETE FROM password_reset_tokens WHERE user_id=?",
                (user["id"],)
            )

            token = make_token()
            expires = (datetime.utcnow() + timedelta(hours=1)).isoformat()

            c.execute(
                "INSERT INTO password_reset_tokens(user_id, token, expires_at) VALUES(?,?,?)",
                (user["id"], token, expires)
            )
            c.commit()
            c.close()

            link = url_for("reset_password", token=token, _external=True)

            sent = False
            try:
                sent = send_email(
                    user["email"],
                    "Reset your Indian Physios password",
                    f"""Hello {user["name"]},

We received a request to reset your Indian Physios password.

Use the link below to create a new password:

{link}

This link will expire in 1 hour.

If you did not request a password reset, you can safely ignore this email.

Indian Physios"""
                )
            except Exception as e:
                app.logger.exception(e)

            if not sent:
                print("PASSWORD RESET LINK:", link)

        flash(
            "If an account exists with that email, a password reset link has been sent.",
            "success"
        )
        return redirect(url_for("login"))

    return render_template("forgot_password.html")


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    c = db()
    row = c.execute(
        "SELECT user_id, expires_at FROM password_reset_tokens WHERE token=?",
        (token,)
    ).fetchone()

    if not row:
        c.close()
        flash("Invalid or expired password reset link.", "error")
        return redirect(url_for("login"))

    if datetime.fromisoformat(row["expires_at"]) < datetime.utcnow():
        c.execute(
            "DELETE FROM password_reset_tokens WHERE token=?",
            (token,)
        )
        c.commit()
        c.close()
        flash("This password reset link has expired.", "error")
        return redirect(url_for("forgot_password"))

    if request.method == "POST":
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if len(password) < 10:
            c.close()
            flash("Password must be at least 10 characters long.", "error")
            return redirect(url_for("reset_password", token=token))

        if password != confirm_password:
            c.close()
            flash("Passwords do not match.", "error")
            return redirect(url_for("reset_password", token=token))

        password_hash = generate_password_hash(password, method="pbkdf2:sha256:600000")

        c.execute(
            "UPDATE users SET password_hash=? WHERE id=?",
            (password_hash, row["user_id"])
        )
        c.execute(
            "DELETE FROM password_reset_tokens WHERE token=?",
            (token,)
        )
        c.commit()
        c.close()

        session.clear()
        flash("Your password has been reset successfully. You can now log in.", "success")
        return redirect(url_for("login"))

    c.close()
    return render_template("reset_password.html", token=token)


@app.route("/logout")
def logout():
 session.clear(); return redirect(url_for("home"))

@app.route("/profile/edit",methods=["GET","POST"])
def edit_profile():
    login_redirect = require_login()
    if login_redirect:
        return login_redirect
    u=current_user()
    if request.method=="POST":
        name=request.form.get("name","").strip(); pincode=request.form.get("pincode","").strip()
        if not name or not valid_pincode(pincode): flash("Name and a valid 6-digit PIN code are required.","error"); return redirect(url_for("edit_profile"))
        raw_website=request.form.get("website","").strip(); website=safe_website(raw_website)
        if raw_website and not website: flash("Website must be a normal web address starting with http:// or https://.","error"); return redirect(url_for("edit_profile"))
        photo=u["photo"]; photo_data=None; photo_mime=u["photo_mime"]
        data,mime,ext,photo_error=read_photo_upload(request.files.get("photo"))
        if photo_error: flash(photo_error,"error"); return redirect(url_for("edit_profile"))
        if data: photo=f"user_{u['id']}_{secrets.token_hex(8)}.{ext}"; photo_data=data; photo_mime=mime
        years,year_error=read_year_fields(request.form)
        if year_error: flash(year_error,"error"); return redirect(url_for("edit_profile"))
        feature_on_home=1 if request.form.get("feature_on_home") else 0
        email_digest=1 if request.form.get("email_digest") else 0
        c=db(); c.execute("UPDATE users SET email_digest=?,name=?,phone=?,qualification=?,specialization=?,state=?,city=?,pincode=?,bio=?,clinic=?,experience=?,education=?,website=?,photo=?,photo_data=COALESCE(?,photo_data),photo_mime=?,graduation_year=?,mpt_year=?,birth_year=?,feature_on_home=? WHERE id=?",(email_digest,clean_text(name),clean_text(request.form.get("phone",""),30),clean_text(request.form.get("qualification","")),clean_text(request.form.get("specialization","")),normalize_state(request.form.get("state","")),clean_text(request.form.get("city","")),pincode,request.form.get("bio","").strip()[:3000],clean_text(request.form.get("clinic",""),200),clean_text(request.form.get("experience","")),clean_text(request.form.get("education",""),200),website,photo,photo_data,photo_mime,years["graduation_year"],years["mpt_year"],years["birth_year"],feature_on_home,u["id"])); c.commit(); c.close()
        was_verified=bool(u["verified_physio"]); verified=sync_verified_badge(u["id"])
        if verified and not was_verified: flash("Profile updated. Your profile is complete, so you now have the Verified badge.","success")
        else: flash("Profile updated successfully.","success")
        return redirect(url_for("profile",user_id=u["id"]))
    return render_template("edit_profile.html",user=u,feature_missing=[] if is_legacy_profile(u) else featured_missing(u),verify_missing=verification_missing(u))

# Photo sizes for ?size=. Cards and avatars get a small JPEG instead of the full upload (some uploads are 2 MB),
# because large photos often failed to finish downloading on phones and showed as broken images.
PHOTO_SIZES = {"sm": 160, "card": 640}
_photo_cache = {}
_photo_cache_lock = threading.Lock()
PHOTO_CACHE_MAX = 300

def resized_photo(data, max_side):
    """Return (bytes, mime) for a JPEG no larger than max_side, or None if the image can't be read."""
    try:
        from PIL import Image, ImageOps
        img = Image.open(BytesIO(data))
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "L"):
            bg = Image.new("RGB", img.size, (255, 255, 255))
            bg.paste(img.convert("RGBA"), mask=img.convert("RGBA").split()[-1])
            img = bg
        img.thumbnail((max_side, max_side))
        out = BytesIO(); img.save(out, "JPEG", quality=82, optimize=True, progressive=True)
        return out.getvalue(), "image/jpeg"
    except Exception:
        return None

# Who may see whose photo, cached briefly so a page full of photo cards doesn't cost several
# database round trips (about 0.2 s each to Mumbai) per photo. A photo that moderators hide, or
# a profile that is disabled, stops being served within PHOTO_META_TTL seconds.
PHOTO_META_TTL = 60

def _photo_meta_for(user_id):
    now = time.monotonic()
    with _photo_cache_lock:
        hit = _photo_meta.get(user_id)
    if hit and hit[0] > now:
        return hit[1]
    c = db()
    try:
        u = c.execute("SELECT photo,photo_mime,verified_email,disabled FROM users WHERE id=?", (user_id,)).fetchone()
        if u:
            hidden = c.execute("SELECT status FROM content_moderation WHERE content_type=? AND content_id=?",
                               ("profile", user_id)).fetchone()
            meta = {"photo": u["photo"], "mime": u["photo_mime"],
                    "public": bool(u["verified_email"]) and not u["disabled"] and not (hidden and hidden["status"] == "hidden")}
        else:
            meta = None
    finally:
        c.close()
    with _photo_cache_lock:
        if len(_photo_meta) >= PHOTO_CACHE_MAX: _photo_meta.pop(next(iter(_photo_meta)))
        _photo_meta[user_id] = (now + PHOTO_META_TTL, meta)
    return meta

@app.route("/media/profile/<int:user_id>")
def profile_media(user_id):
    # Public, because Find a Physio and public profiles are shown to logged-out patients.
    # Photos of unverified, disabled or hidden profiles are only shown to the owner and staff.
    # The full-size original is only for signed-in members. Logged-out visitors (and link-preview
    # bots) get the card size, which is all any public page shows, so nobody can lift the
    # original upload from a public link.
    size = request.args.get("size", "")
    max_side = PHOTO_SIZES.get(size)
    meta = _photo_meta_for(user_id)
    if not meta: abort(404)
    privileged = False
    if not meta["public"]:
        # Only look up the signed-in person when the photo isn't public anyway.
        viewer = current_user()
        privileged = bool(viewer and (viewer["id"] == user_id or viewer["role"] in STAFF_ROLES))
        if not privileged: abort(404)
    if not max_side and not privileged and not current_user():
        return redirect(url_for("profile_media", user_id=user_id, size="card"))
    # The stored file name changes on every upload, so it identifies this exact photo.
    etag = secure_filename(f"{user_id}-{meta['photo'] or 'none'}-{size or 'full'}")
    cache_control = ("private" if privileged or not max_side else "public") + ", max-age=86400"
    if request.if_none_match and etag in request.if_none_match:
        return ("", 304, {"ETag": f'"{etag}"', "Cache-Control": cache_control})
    key = (user_id, meta["photo"], size)
    with _photo_cache_lock: cached = _photo_cache.get(key)
    if cached:
        data, mime = cached
    else:
        c=db()
        try: row=c.execute("SELECT photo_data FROM users WHERE id=?",(user_id,)).fetchone()
        finally: c.close()
        if not row or not row["photo_data"]: abort(404)
        data, mime = bytes(row["photo_data"]), meta["mime"] or "image/jpeg"
        if max_side:
            small = resized_photo(data, max_side)
            if small and len(small[0]) < len(data): data, mime = small
            with _photo_cache_lock:
                if len(_photo_cache) >= PHOTO_CACHE_MAX: _photo_cache.pop(next(iter(_photo_cache)))
                _photo_cache[key] = (data, mime)
    resp = send_file(BytesIO(data), mimetype=mime, max_age=86400, etag=False, conditional=False)
    resp.set_etag(etag)
    # Owner/staff-only photos and full-size originals must not be stored by shared caches.
    resp.headers["Cache-Control"] = cache_control
    return resp

@app.route("/dashboard")
def dashboard():
    login_redirect = require_login()
    if login_redirect:
        return login_redirect

    u = current_user()
    c = db()

    connection_count = c.execute("""
        SELECT COUNT(*) AS n
        FROM connections
        WHERE (requester_id=? OR receiver_id=?)
          AND status='accepted'
    """, (u["id"], u["id"])).fetchone()["n"]

    post_count = c.execute("""
        SELECT COUNT(*) AS n
        FROM posts
        WHERE user_id=?
    """, (u["id"],)).fetchone()["n"]

    event_count = c.execute("""
        SELECT COUNT(*) AS n
        FROM events
        WHERE user_id=?
    """, (u["id"],)).fetchone()["n"]

    unread_messages = c.execute("""
        SELECT COUNT(*) AS n
        FROM messages
        WHERE receiver_id=? AND read_at IS NULL
    """, (u["id"],)).fetchone()["n"]

    unread_patient_inquiries = c.execute("""
        SELECT COUNT(*) AS n
        FROM patient_inquiries
        WHERE physio_id=? AND read_at IS NULL
    """, (u["id"],)).fetchone()["n"]

    unread_notifications = c.execute("""
        SELECT COUNT(*) AS n
        FROM notifications
        WHERE user_id=? AND read_at IS NULL
    """, (u["id"],)).fetchone()["n"]

    c.close()

    return render_template(
        "dashboard.html",
        user=u,
        connection_count=connection_count,
        post_count=post_count,
        event_count=event_count,
        unread_messages=unread_messages,
        unread_patient_inquiries=unread_patient_inquiries,
        unread_notifications=unread_notifications,
        # Only offer "Share my profile" when the public profile page actually opens for others.
        profile_is_public=public_profile(u["id"]) is not None,
        completion=profile_completion(u)
    )

REPORTABLE_TYPES = {"profile", "post", "job", "event", "message"}
REPORT_REASONS = {"spam", "harassment", "misinformation", "inappropriate", "impersonation", "other"}
STAFF_ROLES = {"super_admin", "admin", "moderator"}


def moderation_status(content_type, content_id):
    c = db()
    row = c.execute("SELECT status FROM content_moderation WHERE content_type=? AND content_id=?", (content_type, content_id)).fetchone()
    c.close()
    return row["status"] if row else "visible"


def report_target_exists(c, content_type, content_id):
    table = {"profile":"users", "post":"posts", "job":"jobs", "event":"events", "message":"messages"}.get(content_type)
    if not table:
        return False
    return c.execute(f"SELECT id FROM {table} WHERE id=?", (content_id,)).fetchone() is not None


def moderation_record(c, content_type, content_id):
    return c.execute("SELECT * FROM content_moderation WHERE content_type=? AND content_id=?", (content_type, content_id)).fetchone()


def report_content_form(content_type, content_id):
    if content_type not in REPORTABLE_TYPES:
        abort(400)
    login_redirect = require_login()
    if login_redirect:
        return login_redirect
    reporter = current_user()
    if request.method == "POST":
        if not rate_limit(f"report:{reporter['id']}", 8, 3600):
            flash("You have reached the reporting limit. Please try again later.", "error")
            return redirect(request.referrer or url_for("dashboard"))
        reason = request.form.get("reason", "").strip()
        details = request.form.get("details", "").strip()[:1000]
        c = db()
        if not report_target_exists(c, content_type, content_id):
            c.close(); abort(404)
        if content_type == "message":
            participant = c.execute("SELECT id FROM messages WHERE id=? AND (sender_id=? OR receiver_id=?)", (content_id, reporter["id"], reporter["id"])).fetchone()
            if not participant:
                c.close(); abort(404)
        if content_type == "profile" and content_id == reporter["id"]:
            c.close(); abort(400)
        prior = c.execute("SELECT id FROM content_reports WHERE reporter_id=? AND content_type=? AND content_id=? AND status='pending'", (reporter["id"], content_type, content_id)).fetchone()
        if prior:
            c.close(); flash("You have already reported this content.", "info")
            return redirect(request.referrer or url_for("dashboard"))
        if reason not in REPORT_REASONS:
            c.close(); abort(400)
        c.execute("INSERT INTO content_reports(reporter_id,content_type,content_id,reason,details,status,created_at) VALUES(?,?,?,?,?,'pending',?)", (reporter["id"],content_type,content_id,reason,details,now()))
        c.commit(); c.close()
        flash("Thank you. Your report has been submitted for review.", "success")
        return redirect(request.referrer or url_for("dashboard"))
    abort(405)


def reported_content_summary(c, content_type, content_id):
    table = {"profile":"users", "post":"posts", "job":"jobs", "event":"events", "message":"messages"}.get(content_type)
    if not table:
        return "Content unavailable"
    row = c.execute(f"SELECT * FROM {table} WHERE id=?", (content_id,)).fetchone()
    if not row:
        return "Content no longer exists"
    if content_type == "profile": return f"Profile: {row['name']} (user #{content_id})"
    if content_type == "post": return f"Post: {row['title']} — {row['body'][:500]}"
    if content_type == "job": return f"Job: {row['title']} at {row['organization']} — {row['description'][:500]}"
    if content_type == "event": return f"Event: {row['title']} — {row['description'][:500]}"
    # Only the exact reported message is shown to staff; no inbox/thread browsing.
    return f"Reported message #{content_id}: {row['body'][:500]}"


@app.route("/profile/<int:user_id>")
def profile(user_id):
    login_redirect = require_login()
    if login_redirect:
        return login_redirect
    c=db(); u=c.execute(f"SELECT {USER_COLUMNS} FROM users WHERE id=?",(user_id,)).fetchone(); c.close()
    if not u: abort(404)
    viewer=current_user()
    if moderation_status("profile", user_id) == "hidden" and (not viewer or viewer["role"] not in STAFF_ROLES) and (not viewer or viewer["id"] != user_id): abort(404)
    own_public=bool(viewer and viewer["id"]==user_id and public_profile(user_id))
    return render_template("profile.html",user=u,profile_is_public=own_public)

@app.route("/directory")
def directory():
    login_redirect = require_login()
    if login_redirect:
        return login_redirect
    q=request.args.get("q","").strip(); state=request.args.get("state","").strip(); city=request.args.get("city","").strip(); pincode=request.args.get("pincode","").strip(); specialization=request.args.get("specialization","").strip(); c=db()
    if q or state or city or pincode or specialization:
        like=f"%{q}%"; sl=f"%{specialization}%"; pl=f"%{pincode}%"; cl=f"%{city.lower()}%"; users=c.execute(f"SELECT {USER_COLUMNS_Q} FROM users LEFT JOIN content_moderation cm ON cm.content_type='profile' AND cm.content_id=users.id WHERE COALESCE(cm.status,'visible')='visible' AND users.disabled=0 AND users.verified_email=1 AND COALESCE(users.role,'user') NOT IN ('super_admin','admin','moderator') AND LOWER(users.email)<>? AND (users.name LIKE ? OR users.specialization LIKE ? OR users.qualification LIKE ? OR users.city LIKE ?) AND (?='' OR LOWER(TRIM(users.state))=?) AND (?='' OR LOWER(users.city) LIKE ?) AND (?='' OR users.pincode LIKE ?) AND (?='' OR users.specialization LIKE ?) ORDER BY users.name",(admin_email(),like,like,like,like,state,state.lower(),city,cl,pincode,pl,specialization,sl)).fetchall()
    else: users=c.execute(f"SELECT {USER_COLUMNS_Q} FROM users LEFT JOIN content_moderation cm ON cm.content_type='profile' AND cm.content_id=users.id WHERE users.verified_email=1 AND users.disabled=0 AND COALESCE(cm.status,'visible')='visible' AND COALESCE(users.role,'user') NOT IN ('super_admin','admin','moderator') AND LOWER(users.email)<>? ORDER BY users.name",(admin_email(),)).fetchall()
    c.close(); return render_template("directory.html",users=users,q=q,state=state,city=city,pincode=pincode,specialization=specialization,states=INDIAN_STATES)

# Keep the existing connection, messaging, community, jobs, home visits, notifications, events and admin routes.
@app.route("/find-physio")
def find_physio():
    name = request.args.get("name", "").strip()
    state = request.args.get("state", "").strip()
    city = request.args.get("city", "").strip()
    pincode = request.args.get("pincode", "").strip()
    specialization = request.args.get("specialization", "").strip()
    education = request.args.get("education", "").strip()
    experience = request.args.get("experience", "").strip()
    # The homepage has one "City or PIN code" box: digits mean a PIN code, anything else a city.
    location = request.args.get("location", "").strip()
    if location:
        if location.isdigit():
            pincode = pincode or location
        else:
            city = city or location

    criteria = [
        name,
        state,
        city,
        pincode,
        specialization,
        education,
        experience,
    ]

    users = []
    searched = any(criteria)

    if searched:
        # Staff accounts (super admin, admin, moderator, and the ADMIN_EMAIL owner account)
        # are not physiotherapist listings, so patients never see them.
        conditions = [
            "verified_email=1",
            "disabled=0",
            "COALESCE(users.role,'user') NOT IN ('super_admin','admin','moderator')",
            "LOWER(users.email)<>?"
        ]
        params = [admin_email()]

        search_fields = [
            ("name", name),
            ("state", state),
            ("city", city),
            ("pincode", pincode),
            ("specialization", specialization),
            ("education", education),
            ("experience", experience),
        ]

        for column, value in search_fields:
            if value:
                conditions.append(
                    f"LOWER(TRIM(COALESCE({column}, ''))) LIKE LOWER(?)"
                )
                params.append(f"%{value}%")

        c = db()

        query = f"""
            SELECT
                users.id,
                users.name,
                users.specialization,
                education,
                experience,
                city,
                state,
                pincode,
                photo,
                verified_physio
            FROM users
            LEFT JOIN content_moderation cm ON cm.content_type='profile' AND cm.content_id=users.id
            WHERE COALESCE(cm.status,'visible')='visible' AND {' AND '.join(conditions)}
            ORDER BY verified_physio DESC, name
        """

        users = c.execute(query, tuple(params)).fetchall()
        c.close()

    return render_template(
        "find_physio.html",
        users=users,
        searched=searched
    )

def public_profile(user_id):
    # The patient-facing profile: only verified, active, visible physio accounts (never staff).
    c = db()
    user = c.execute("""
        SELECT id, name, specialization, education,
               experience, city, state, pincode,
               photo, bio, clinic, website, verified_physio
        FROM users
        WHERE id=? AND verified_email=1 AND disabled=0
          AND COALESCE(role,'user') NOT IN ('super_admin','admin','moderator') AND LOWER(email)<>?
          AND COALESCE((SELECT status FROM content_moderation cm WHERE cm.content_type='profile' AND cm.content_id=users.id),'visible')='visible'
    """, (user_id, admin_email())).fetchone()
    c.close()
    return user

@app.route("/public-physio/<int:user_id>")
def public_physio(user_id):
    user = public_profile(user_id)

    if not user:
        abort(404)

    return render_template(
        "public_physio.html",
        user=user
    )

# ---------------------------------------------------------------------------
# SEO city landing pages: /physiotherapist-in-<city>. The list of cities lives in seo_cities.py.
from seo_cities import CITIES, CITY_BY_SLUG, city_match_names
app.jinja_env.globals["seo_cities"] = CITIES  # footer "Browse by City" links

PUBLIC_PHYSIO_WHERE = (
    "users.verified_email=1 AND users.disabled=0 "
    "AND COALESCE(users.role,'user') NOT IN ('super_admin','admin','moderator') AND LOWER(users.email)<>? "
    "AND COALESCE(cm.status,'visible')='visible'"
)

def city_physios(city, name="", specialization="", pincode=""):
    # Same rules as /find-physio: verified email, active, not staff, not hidden by moderation.
    names = city_match_names(city)
    conditions = [PUBLIC_PHYSIO_WHERE, "LOWER(TRIM(COALESCE(users.city,''))) IN (" + ",".join("?" for _ in names) + ")"]
    params = [admin_email()] + names
    for column, value in (("users.name", name), ("users.specialization", specialization), ("users.pincode", pincode)):
        if value:
            conditions.append(f"LOWER(COALESCE({column},'')) LIKE LOWER(?)")
            params.append(f"%{value}%")
    c = db()
    rows = c.execute(f"""
        SELECT users.id, users.name, users.specialization, users.education, users.experience,
               users.city, users.state, users.pincode, users.photo, users.verified_physio
        FROM users
        LEFT JOIN content_moderation cm ON cm.content_type='profile' AND cm.content_id=users.id
        WHERE {' AND '.join(conditions)}
        ORDER BY users.verified_physio DESC, users.name
    """, tuple(params)).fetchall()
    c.close()
    return rows

def city_counts():
    # Number of listed physios per landing-page city, for the "Browse by city" page.
    c = db()
    rows = c.execute(f"""
        SELECT LOWER(TRIM(COALESCE(users.city,''))) AS city_key, COUNT(*) AS n
        FROM users
        LEFT JOIN content_moderation cm ON cm.content_type='profile' AND cm.content_id=users.id
        WHERE {PUBLIC_PHYSIO_WHERE}
        GROUP BY LOWER(TRIM(COALESCE(users.city,'')))
    """, (admin_email(),)).fetchall()
    c.close()
    by_key = {r["city_key"]: r["n"] for r in rows}
    return {city["slug"]: sum(by_key.get(n, 0) for n in city_match_names(city)) for city in CITIES}

def json_ld(data):
    # JSON for a <script type="application/ld+json"> block; "</" is escaped so it can't close the tag.
    return json.dumps(data, ensure_ascii=False).replace("</", "<\\/")

@app.route("/physiotherapists")
def browse_cities():
    counts = city_counts()
    states = {}
    for city in CITIES:
        states.setdefault(city["state"], []).append(city)
    data = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": "Find a Physiotherapist by City",
        "url": site_url("browse_cities"),
        "hasPart": [{"@type": "WebPage", "name": f"Physiotherapists in {c['name']}", "url": site_url("city_page", slug=c["slug"])} for c in CITIES],
    }
    return render_template("browse_cities.html", cities=CITIES, states=states, counts=counts, structured_data=json_ld(data))

@app.route("/physiotherapist-in-<slug>")
def city_page(slug):
    if slug != slug.lower():
        return redirect(url_for("city_page", slug=slug.lower(), **request.args), code=301)
    city = CITY_BY_SLUG.get(slug)
    if not city:
        abort(404)
    name = request.args.get("name", "").strip()[:100]
    specialization = request.args.get("specialization", "").strip()[:100]
    pincode = request.args.get("pincode", "").strip()[:10]
    filtered = bool(name or specialization or pincode)
    physios = city_physios(city, name, specialization, pincode)
    page_url = site_url("city_page", slug=slug)

    items = []
    for i, p in enumerate(physios, start=1):
        business = {
            "@type": "Physiotherapy",
            "name": p["name"],
            "url": site_url("public_physio", user_id=p["id"]),
            "address": {
                "@type": "PostalAddress",
                "addressLocality": (p["city"] or city["name"]).strip(),
                "addressRegion": (p["state"] or city["state"]).strip(),
                "addressCountry": "IN",
            },
        }
        if p["pincode"]:
            business["address"]["postalCode"] = str(p["pincode"]).strip()
        if p["specialization"]:
            business["description"] = f"{p['specialization']} physiotherapist in {city['name']}"
        if p["photo"]:
            business["image"] = site_url("profile_media", user_id=p["id"], size="card")
        items.append({"@type": "ListItem", "position": i, "item": business})

    data = [
        {
            "@context": "https://schema.org",
            "@type": "CollectionPage",
            "name": f"Physiotherapists in {city['name']}",
            "url": page_url,
            "about": {"@type": "City", "name": city["name"], "containedInPlace": {"@type": "State", "name": city["state"]}},
            "mainEntity": {"@type": "ItemList", "numberOfItems": len(items), "itemListElement": items},
        },
        {
            "@context": "https://schema.org",
            "@type": "BreadcrumbList",
            "itemListElement": [
                {"@type": "ListItem", "position": 1, "name": "Home", "item": site_url("home")},
                {"@type": "ListItem", "position": 2, "name": "Physiotherapists by city", "item": site_url("browse_cities")},
                {"@type": "ListItem", "position": 3, "name": city["name"], "item": page_url},
            ],
        },
    ]
    nearby = [c for c in CITIES if c["state"] == city["state"] and c["slug"] != slug]
    others = [c for c in CITIES if c["state"] != city["state"]]
    return render_template(
        "city_page.html", city=city, physios=physios, filtered=filtered, name=name,
        specialization=specialization, pincode=pincode, canonical_url=page_url,
        nearby=nearby, others=others, structured_data=json_ld(data),
    )

def notify_physio_of_inquiry(recipient):
    # Tell the physio a patient wrote, without putting the patient's health details in the email.
    if not recipient:
        return
    link = (APP_BASE_URL or request.host_url.rstrip("/")) + url_for("messages")
    try:
        send_email(
            recipient["email"],
            "New patient message on Indian Physios",
            f"Hello {recipient['name']},\n\nA patient has sent you a message through your Indian Physios profile.\n\nLog in to read and reply:\n{link}\n\nIndian Physios",
        )
    except Exception as e:
        app.logger.exception(e)

# ---------------------------------------------------------------------------
# Phone notifications (web push). A physio turns them on per device from the Messages page.
# Needs VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY in the environment; without them the feature
# stays hidden and nothing is sent. Notifications never contain the message text.
try:
    from pywebpush import webpush, WebPushException
except ImportError:
    webpush = None
    WebPushException = Exception

MAX_PUSH_DEVICES = 10

def vapid_public_key():
    return os.environ.get("VAPID_PUBLIC_KEY", "").strip()

def push_enabled():
    return bool(webpush and vapid_public_key() and os.environ.get("VAPID_PRIVATE_KEY", "").strip())

def vapid_subject():
    subject = os.environ.get("VAPID_SUBJECT", "").strip()
    return subject or (APP_BASE_URL or "https://indianphysios.onrender.com")

def run_in_background(fn, *args):
    # Push services can take a second or two to answer; don't make the sender wait.
    threading.Thread(target=fn, args=args, daemon=True).start()

def _send_push_now(user_id, payload):
    c = db()
    try:
        subs = c.execute("""SELECT ps.id, ps.endpoint, ps.p256dh, ps.auth FROM push_subscriptions ps
            JOIN users ON users.id=ps.user_id WHERE ps.user_id=? AND COALESCE(users.disabled,0)=0""", (user_id,)).fetchall()
        for sub in subs:
            try:
                webpush(
                    subscription_info={"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
                    data=json.dumps(payload),
                    vapid_private_key=os.environ.get("VAPID_PRIVATE_KEY", "").strip(),
                    vapid_claims={"sub": vapid_subject()},
                    ttl=86400,
                    headers={"Urgency": "high"},
                    timeout=10,
                )
            except WebPushException as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status in (404, 410):
                    # The phone unsubscribed or the browser was reset: forget this device.
                    c.execute("DELETE FROM push_subscriptions WHERE id=?", (sub["id"],)); c.commit()
                else:
                    app.logger.warning("Push to user %s failed: %s", user_id, status or e)
            except Exception as e:
                app.logger.warning("Push to user %s failed: %s", user_id, e)
    finally:
        c.close()

def send_push(user_id, title, body, url, tag):
    if not push_enabled():
        return
    payload = {"title": title, "body": body, "url": url, "tag": tag}
    run_in_background(_send_push_now, user_id, payload)

@app.route("/sw.js")
def service_worker():
    # Served from the site root so it can show notifications for every page.
    response = send_file(os.path.join(app.static_folder, "sw.js"), mimetype="application/javascript", max_age=0)
    response.headers["Cache-Control"] = "no-cache"
    return response

# iPhones ask for /apple-touch-icon*.png at the site root on their own. Those were 404s, and each
# 404 rendered a full page (with database calls) for nothing. Serve the icon instead.
_APPLE_ICON_RE = re.compile(r"^/apple-touch-icon(-\d+x\d+)?(-precomposed)?\.png$")

@app.before_request
def apple_touch_icon():
    if request.method in ("GET", "HEAD") and _APPLE_ICON_RE.match(request.path):
        resp = send_file(os.path.join(app.static_folder, "images", "apple-touch-icon.png"), mimetype="image/png", max_age=604800)
        resp.headers["Cache-Control"] = "public, max-age=604800"
        return resp

@app.route("/manifest.webmanifest")
def web_manifest():
    # Lets phones "Add to Home Screen". iPhones only allow notifications for sites added this way.
    manifest = {
        "name": "Indian Physios",
        "short_name": "Indian Physios",
        "start_url": url_for("dashboard"),
        "scope": "/",
        "display": "standalone",
        "background_color": "#ffffff",
        "theme_color": "#0b6e4f",
        "icons": [
            {"src": url_for("static", filename="images/icon-192.png"), "sizes": "192x192", "type": "image/png"},
            {"src": url_for("static", filename="images/icon-512.png"), "sizes": "512x512", "type": "image/png"},
        ],
    }
    response = app.response_class(json.dumps(manifest), mimetype="application/manifest+json")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response

def _push_user_or_error():
    u = current_user()
    if not u or u["disabled"]:
        return None, (jsonify(error="Please log in again."), 401)
    if not push_enabled():
        return None, (jsonify(error="Phone notifications are not available yet."), 503)
    return u, None

@app.route("/push/subscribe", methods=["POST"])
def push_subscribe():
    u, error = _push_user_or_error()
    if error: return error
    data = request.get_json(silent=True) or {}
    endpoint = str(data.get("endpoint") or "")
    keys = data.get("keys") or {}
    p256dh, auth = str(keys.get("p256dh") or ""), str(keys.get("auth") or "")
    if (not endpoint.startswith("https://") or len(endpoint) > 1000 or not p256dh or not auth
            or len(p256dh) > 200 or len(auth) > 100):
        return jsonify(error="This browser sent an invalid subscription."), 400
    if not rate_limit(f"push_subscribe:{u['id']}", 20, 3600):
        return jsonify(error="Too many attempts. Please try again later."), 429
    c = db()
    # One device belongs to whoever turned notifications on there most recently.
    c.execute("DELETE FROM push_subscriptions WHERE endpoint=?", (endpoint,))
    # The live table (created by the older app in Sep 2026) also has updated_at NOT NULL and enabled.
    ts = now()
    c.execute("INSERT INTO push_subscriptions(user_id,endpoint,p256dh,auth,created_at,updated_at,enabled) VALUES(?,?,?,?,?,?,1)",
              (u["id"], endpoint, p256dh, auth, ts, ts))
    old = c.execute("SELECT id FROM push_subscriptions WHERE user_id=? ORDER BY id DESC", (u["id"],)).fetchall()[MAX_PUSH_DEVICES:]
    for row in old:
        c.execute("DELETE FROM push_subscriptions WHERE id=?", (row["id"],))
    c.commit(); c.close()
    return jsonify(ok=True)

@app.route("/push/unsubscribe", methods=["POST"])
def push_unsubscribe():
    u = current_user()
    if not u:
        return jsonify(error="Please log in again."), 401
    endpoint = str((request.get_json(silent=True) or {}).get("endpoint") or "")
    c = db()
    c.execute("DELETE FROM push_subscriptions WHERE endpoint=? AND user_id=?", (endpoint, u["id"]))
    c.commit(); c.close()
    return jsonify(ok=True)

@app.route("/push/test", methods=["POST"])
def push_test():
    u, error = _push_user_or_error()
    if error: return error
    if not rate_limit(f"push_test:{u['id']}", 5, 3600):
        return jsonify(error="Too many test notifications. Please try again later."), 429
    send_push(u["id"], "Notifications are on", "You'll get an alert here when someone messages you on Indian Physios.",
              url_for("messages"), "test")
    return jsonify(ok=True)

@app.route("/patient-message/<int:user_id>", methods=["GET", "POST"])
def patient_message(user_id):
    c = db()

    physio = c.execute("""
        SELECT id, name, specialization, city, state
        FROM users
        WHERE id=? AND verified_email=1 AND disabled=0
          AND COALESCE(role,'user') NOT IN ('super_admin','admin','moderator') AND LOWER(email)<>?
          AND COALESCE((SELECT status FROM content_moderation cm WHERE cm.content_type='profile' AND cm.content_id=users.id),'visible')='visible'
    """, (user_id, admin_email())).fetchone()

    c.close()

    if not physio:
        abort(404)

    if request.method == "POST":
        patient_name = request.form.get("patient_name", "").strip()
        patient_email = request.form.get("patient_email", "").strip()
        body = request.form.get("body", "").strip()

        if not patient_name or len(patient_name) > 120:
            flash("Please enter your name.", "error")
            return render_template("patient_message.html", physio=physio)

        if not patient_email or len(patient_email) > 254 or "@" not in patient_email:
            flash("Please enter a valid email address.", "error")
            return render_template("patient_message.html", physio=physio)

        if not body or len(body) > 5000:
            flash("Message must be between 1 and 5,000 characters.", "error")
            return render_template("patient_message.html", physio=physio)

        if not rate_limit(
            f"patient_message:{client_ip()}",
            5,
            3600
        ) or not rate_limit(f"patient_message_to:{physio['id']}", 20, 3600):
            flash("Too many messages. Please try again later.", "error")
            return render_template("patient_message.html", physio=physio)

        if request.form.get("website_url", "").strip():
            # Honeypot field that real visitors never see; pretend success so bots learn nothing.
            flash("Your message has been sent to the physiotherapist.", "success")
            return redirect(url_for("public_physio", user_id=physio["id"]))

        c = db()
        since = (datetime.utcnow() - timedelta(minutes=10)).isoformat(timespec="seconds")
        duplicate = c.execute("""
            SELECT id FROM patient_inquiries
            WHERE physio_id=? AND LOWER(patient_email)=LOWER(?) AND body=? AND created_at>=?
        """, (physio["id"], patient_email, body, since)).fetchone()
        if duplicate:
            c.close()
            flash("Your message has been sent to the physiotherapist.", "success")
            return redirect(url_for("public_physio", user_id=physio["id"]))
        cur = c.execute("""
            INSERT INTO patient_inquiries
            (physio_id, patient_name, patient_email, body, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (
            physio["id"],
            patient_name,
            patient_email,
            body,
            now()
        ))
        inquiry_id = cur.lastrowid
        c.commit()
        recipient = c.execute("SELECT email, name FROM users WHERE id=?", (physio["id"],)).fetchone()
        c.close()

        notify_physio_of_inquiry(recipient)
        # The patient's name and message stay off the lock screen.
        send_push(physio["id"], "New patient message", "A patient messaged you through your Indian Physios profile. Tap to read.",
                  url_for("patient_inquiry", inquiry_id=inquiry_id), f"patient-{inquiry_id}")

        flash(
            "Your message has been sent to the physiotherapist.",
            "success"
        )

        return redirect(
            url_for("public_physio", user_id=physio["id"])
        )

    return render_template(
        "patient_message.html",
        physio=physio
    )

@app.route("/connect/<int:user_id>",methods=["POST"])
def connect(user_id):
    login_redirect = require_login()
    if login_redirect:
        return login_redirect
    u=current_user()
    if user_id==u["id"]: flash("You cannot connect with yourself.","error"); return redirect(url_for("profile",user_id=user_id))
    c=db(); target=c.execute("SELECT id FROM users WHERE id=?",(user_id,)).fetchone()
    if not target: c.close(); abort(404)
    existing=c.execute("SELECT * FROM connections WHERE (requester_id=? AND receiver_id=?) OR (requester_id=? AND receiver_id=?)",(u["id"],user_id,user_id,u["id"])).fetchone()
    if existing: flash("A connection request already exists.","error")
    else: c.execute("INSERT INTO connections(requester_id,receiver_id,status,created_at) VALUES(?,?,?,?)",(u["id"],user_id,"pending",now())); c.commit(); flash("Connection request sent.","success")
    c.close(); return redirect(url_for("profile",user_id=user_id))

@app.route("/connections")
def connections():
    login_redirect = require_login()
    if login_redirect:
        return login_redirect
    u=current_user()
    c=db(); incoming=c.execute("SELECT connections.id,users.id AS user_id,users.name,users.photo,users.specialization,users.city,users.state FROM connections JOIN users ON users.id=connections.requester_id WHERE connections.receiver_id=? AND connections.status='pending' ORDER BY connections.id DESC",(u["id"],)).fetchall(); outgoing=c.execute("SELECT connections.id,users.id AS user_id,users.name,users.photo,users.specialization,users.city,users.state FROM connections JOIN users ON users.id=connections.receiver_id WHERE connections.requester_id=? AND connections.status='pending' ORDER BY connections.id DESC",(u["id"],)).fetchall(); accepted=c.execute("SELECT users.id,users.name,users.photo,users.specialization,users.city,users.state FROM connections JOIN users ON users.id=CASE WHEN connections.requester_id=? THEN connections.receiver_id ELSE connections.requester_id END WHERE (connections.requester_id=? OR connections.receiver_id=?) AND connections.status='accepted' ORDER BY users.name",(u["id"],u["id"],u["id"])).fetchall(); c.close(); return render_template("connections.html",incoming=incoming,outgoing=outgoing,accepted=accepted)

@app.route("/connection/<int:connection_id>/<action>",methods=["POST"])
def connection_action(connection_id,action):
    login_redirect = require_login()
    if login_redirect:
        return login_redirect
    u=current_user()
    if action not in ("accept","decline","cancel"):abort(400)
    c=db(); conn=c.execute("SELECT * FROM connections WHERE id=?",(connection_id,)).fetchone()
    if not conn:c.close();abort(404)
    if action=="accept" and conn["receiver_id"]==u["id"] and conn["status"]=="pending":c.execute("UPDATE connections SET status='accepted' WHERE id=?",(connection_id,));flash("Connection accepted.","success")
    elif action=="decline" and conn["receiver_id"]==u["id"] and conn["status"]=="pending":c.execute("DELETE FROM connections WHERE id=?",(connection_id,));flash("Connection declined.","success")
    elif action=="cancel" and conn["requester_id"]==u["id"] and conn["status"]=="pending":c.execute("DELETE FROM connections WHERE id=?",(connection_id,));flash("Connection request cancelled.","success")
    else:flash("That connection action is not available.","error")
    c.commit();c.close();return redirect(url_for("connections"))

def are_connected(a,b):
    c=db(); row=c.execute("SELECT 1 AS ok FROM connections WHERE ((requester_id=? AND receiver_id=?) OR (requester_id=? AND receiver_id=?)) AND status='accepted' LIMIT 1",(a,b,b,a)).fetchone(); c.close(); return bool(row)

@app.route("/messages")
def messages():
    login_redirect = require_login()
    if login_redirect:
        return login_redirect
    u=current_user()
    c=db()
    rows=c.execute("SELECT x.*,users.name,users.photo,users.specialization,users.city FROM (SELECT m.*,CASE WHEN m.sender_id=? THEN m.receiver_id ELSE m.sender_id END AS other_id FROM messages m WHERE m.sender_id=? OR m.receiver_id=?) x JOIN users ON users.id=x.other_id WHERE x.id IN (SELECT MAX(m2.id) FROM messages m2 WHERE m2.sender_id=? OR m2.receiver_id=? GROUP BY CASE WHEN m2.sender_id=? THEN m2.receiver_id ELSE m2.sender_id END) ORDER BY x.id DESC",(u["id"],u["id"],u["id"],u["id"],u["id"],u["id"])).fetchall()

    patient_inquiries=c.execute("""
        SELECT id, patient_name, patient_email, body, created_at, read_at
        FROM patient_inquiries
        WHERE physio_id=?
        ORDER BY id DESC
    """,(u["id"],)).fetchall()

    c.close()
    return render_template(
        "messages.html",
        conversations=rows,
        patient_inquiries=patient_inquiries
    )

@app.route("/messages/<int:user_id>",methods=["GET","POST"])
def message_user(user_id):
    login_redirect = require_login()
    if login_redirect:
        return login_redirect
    u=current_user()
    if not can_message(u,user_id): flash("You can message a physiotherapist after you are connected.","error"); return redirect(url_for("profile",user_id=user_id))
    c=db(); target=c.execute(f"SELECT {USER_COLUMNS} FROM users WHERE id=?",(user_id,)).fetchone(); c.close()
    if not target:abort(404)
    if request.method=="POST":
        if not rate_limit(f"message:{u['id']}",60,3600): flash("Message limit reached. Please try again later.","error")
        else:
            body=request.form.get("body","").strip()
            if not body or len(body)>5000:flash("Message must be between 1 and 5,000 characters.","error")
            else:
                c=db();c.execute("INSERT INTO messages(sender_id,receiver_id,body,created_at) VALUES(?,?,?,?)",(u["id"],user_id,body,now()));c.commit();c.close()
                send_push(user_id, f"New message from {u['name']}", "Tap to read and reply on Indian Physios.",
                          url_for("message_user", user_id=u["id"]), f"chat-{u['id']}")
                return redirect(url_for("message_user",user_id=user_id))
    c=db();thread=c.execute("SELECT messages.*,users.name AS sender_name FROM messages JOIN users ON users.id=messages.sender_id WHERE ((sender_id=? AND receiver_id=?) OR (sender_id=? AND receiver_id=?)) AND COALESCE((SELECT status FROM content_moderation cm WHERE cm.content_type='message' AND cm.content_id=messages.id),'visible')='visible' ORDER BY messages.id",(u["id"],user_id,user_id,u["id"])).fetchall();c.execute("UPDATE messages SET read_at=? WHERE sender_id=? AND receiver_id=? AND read_at IS NULL",(now(),user_id,u["id"]));c.commit();c.close();return render_template("message_thread.html",target=target,thread=thread)

@app.route("/patient-inquiry/<int:inquiry_id>")
def patient_inquiry(inquiry_id):
    login_redirect = require_login()
    if login_redirect:
        return login_redirect

    u = current_user()

    c = db()
    inquiry = c.execute("""
        SELECT *
        FROM patient_inquiries
        WHERE id=? AND physio_id=?
    """, (inquiry_id, u["id"])).fetchone()

    if not inquiry:
        c.close()
        abort(404)

    c.execute("""
        UPDATE patient_inquiries
        SET read_at=?
        WHERE id=? AND physio_id=?
    """, (now(), inquiry_id, u["id"]))

    c.commit()
    c.close()

    return render_template(
        "patient_inquiry.html",
        inquiry=inquiry
    )

@app.route("/community",methods=["GET","POST"])
def community():
    login_redirect = require_login()
    if login_redirect:
        return login_redirect
    if request.method=="POST":
        u=current_user()
        if not u:return redirect(url_for("login"))
        if not rate_limit(f"post:{u['id']}",10,3600):flash("Posting limit reached. Please try again later.","error")
        else:
            title=request.form.get("title","").strip();body=request.form.get("body","").strip()
            if title and body and len(title)<=200 and len(body)<=5000:c=db();c.execute("INSERT INTO posts(user_id,title,body,created_at) VALUES(?,?,?,?)",(u["id"],title,body,now()));c.commit();c.close()
        return redirect(url_for("community"))
    c=db();posts=c.execute("SELECT posts.*,users.name,users.photo FROM posts JOIN users ON users.id=posts.user_id LEFT JOIN content_moderation cm ON cm.content_type='post' AND cm.content_id=posts.id WHERE COALESCE(cm.status,'visible')='visible' ORDER BY posts.id DESC").fetchall();c.close();return render_template("community.html",posts=posts)

def clean_job_phone(value):
    """Keeps a phone number readable: digits, spaces, + and -. Returns '' if it has too few digits."""
    v = re.sub(r"[^0-9+\- ]", "", value or "").strip()[:20]
    return v if 10 <= len(re.sub(r"\D", "", v)) <= 13 else ""

def job_whatsapp_number(phone):
    """wa.me needs digits with the country code; a bare 10-digit Indian mobile gets 91 in front."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("0"): digits = digits[1:]
    if len(digits) == 10: digits = "91" + digits
    return digits

def job_apply_text(job):
    return f"Hi, I saw your job post \"{job['title']}\" at {job['organization']} on Indian Physios and would like to apply."

app.jinja_env.globals.update(job_whatsapp_number=job_whatsapp_number, job_apply_text=job_apply_text)

@app.route("/jobs",methods=["GET","POST"])
def jobs():
    login_redirect = require_login()
    if login_redirect:
        return login_redirect
    u=current_user()
    if request.method=="POST":
        if not u:return redirect(url_for("login"))
        title=clean_text(request.form.get("title",""),200); organization=clean_text(request.form.get("organization",""),200)
        city=clean_text(request.form.get("city","")); state=normalize_state(request.form.get("state",""))
        description=request.form.get("description","").strip(); salary=clean_text(request.form.get("salary",""),100)
        phone_raw=request.form.get("contact_phone","").strip(); phone=clean_job_phone(phone_raw)
        email=clean_text(request.form.get("contact_email",""),200).lower()
        if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",email): email=""
        if not (title and organization and city and description) or len(description)>5000:
            flash("Please fill in the job title, clinic name, city and job details.","error")
        elif state not in INDIAN_STATES:
            flash("Please choose the state.","error")
        elif phone_raw and not phone:
            flash("Please enter a valid phone number, for example 98765 43210.","error")
        elif not (phone or email):
            flash("Please add a phone number or email so applicants can contact you.","error")
        elif not rate_limit(f"job:{u['id']}",10,86400):
            flash("You can post up to 10 jobs a day. Please try again tomorrow.","error")
        else:
            c=db();c.execute("INSERT INTO jobs(user_id,title,organization,city,state,description,salary,contact_phone,contact_email,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",(u["id"],title,organization,city,state,description,salary,phone,email,now()));c.commit();c.close();flash("Job posted. Physios can now see it on the Jobs page.","success")
        return redirect(url_for("jobs"))
    q=request.args.get("q","").strip();c=db();like=f"%{q}%";rows=c.execute("SELECT jobs.*,users.name,users.photo FROM jobs JOIN users ON users.id=jobs.user_id LEFT JOIN content_moderation cm ON cm.content_type='job' AND cm.content_id=jobs.id WHERE COALESCE(cm.status,'visible')='visible' AND ((?='') OR jobs.title LIKE ? OR jobs.organization LIKE ? OR jobs.city LIKE ? OR COALESCE(jobs.state,'') LIKE ? OR jobs.description LIKE ?) ORDER BY jobs.created_at DESC, jobs.id DESC",(q,like,like,like,like,like)).fetchall();c.close()
    return render_template("jobs.html",jobs=rows,q=q,states=INDIAN_STATES,me=u)

@app.route("/jobs/<int:job_id>/delete",methods=["POST"])
def delete_job(job_id):
    login_redirect = require_login()
    if login_redirect:
        return login_redirect
    u=current_user(); c=db()
    owned=c.execute("SELECT id FROM jobs WHERE id=? AND user_id=?",(job_id,u["id"])).fetchone()
    if owned: c.execute("DELETE FROM jobs WHERE id=? AND user_id=?",(job_id,u["id"])); c.commit()
    c.close()
    if owned: flash("Job removed.","success")
    else: flash("You can only remove jobs you posted.","error")
    return redirect(url_for("jobs"))

@app.route("/home-visits",methods=["GET","POST"])
def home_visits():
    login_redirect = require_login()
    if login_redirect:
        return login_redirect
    u=current_user()
    if request.method=="POST":
        if not u:return redirect(url_for("login"))
        location=request.form.get("location","").strip();pincode=request.form.get("pincode","").strip();diagnosis=request.form.get("diagnosis","").strip();physio_need=request.form.get("physio_need","").strip();details=request.form.get("details","").strip()
        if not(location and valid_pincode(pincode) and diagnosis and physio_need and details):flash("Please complete all Home Visit fields and enter a valid 6-digit PIN code.","error");return redirect(url_for("home_visits"))
        if not rate_limit(f"homevisit:{u['id']}",10,3600):flash("Home Visit posting limit reached. Please try again later.","error");return redirect(url_for("home_visits"))
        c=db();cur=c.execute("INSERT INTO home_visits(user_id,location,diagnosis,physio_need,details,pincode,created_at) VALUES(?,?,?,?,?,?,?)",(u["id"],location,diagnosis,physio_need,details,pincode,now()));visit_id=cur.lastrowid;nearby=c.execute("SELECT id FROM users WHERE id<>? AND pincode=? AND verified_email=1",(u["id"],pincode)).fetchall()
        for person in nearby:c.execute("INSERT INTO notifications(user_id,home_visit_id,title,body,created_at) VALUES(?,?,?,?,?)",(person["id"],visit_id,"New Home Visit near you",f"A Home Visit opportunity was posted in your PIN code area. Open Home Visits to review the case.",now()))
        c.commit();c.close();flash(f"Home Visit posted successfully. {len(nearby)} physiotherapist(s) in the same PIN code area were notified.","success");return redirect(url_for("home_visits"))
    q=request.args.get("q","").strip();c=db();like=f"%{q}%";visits=c.execute("SELECT home_visits.*,users.name,users.email,users.photo FROM home_visits JOIN users ON users.id=home_visits.user_id WHERE (?='') OR home_visits.location LIKE ? OR home_visits.pincode LIKE ? OR home_visits.diagnosis LIKE ? OR home_visits.physio_need LIKE ? OR home_visits.details LIKE ? ORDER BY home_visits.id DESC",(q,like,like,like,like,like)).fetchall();c.close();return render_template("home_visits.html",visits=visits,q=q)

@app.route("/notifications")
def notifications():
    login_redirect = require_login()
    if login_redirect:
        return login_redirect
    u=current_user()
    c=db();rows=c.execute("SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC",(u["id"],)).fetchall();c.execute("UPDATE notifications SET read_at=? WHERE user_id=? AND read_at IS NULL",(now(),u["id"]));c.commit();c.close();return render_template("notifications.html",notifications=rows)

@app.route("/events",methods=["GET","POST"])
def events():
    login_redirect = require_login()
    if login_redirect:
        return login_redirect
    if request.method=="POST":
        u=current_user()
        if not u:return redirect(url_for("login"))
        fields=[request.form.get(x,"").strip() for x in ("title","location","event_date","description")]
        if all(fields):c=db();c.execute("INSERT INTO events(user_id,title,location,event_date,description,created_at) VALUES(?,?,?,?,?,?)",(u["id"],*fields,now()));c.commit();c.close();flash("Event posted successfully.","success")
        return redirect(url_for("events"))
    c=db();rows=c.execute("SELECT events.*,users.name,users.photo FROM events JOIN users ON users.id=events.user_id LEFT JOIN content_moderation cm ON cm.content_type='event' AND cm.content_id=events.id WHERE COALESCE(cm.status,'visible')='visible' ORDER BY event_date").fetchall();c.close();today=datetime.utcnow().date().isoformat();upcoming=[e for e in rows if str(e["event_date"])>=today];past=[e for e in rows if str(e["event_date"])<today][::-1];return render_template("events.html",events=upcoming+past,upcoming=upcoming,past=past)

@app.route("/admin")
def admin():
    require_admin()
    q=request.args.get("q","").strip()
    c=db()
    if q:
        like=f"%{q}%"
        users=c.execute(
            f"SELECT {USER_COLUMNS} FROM users WHERE name LIKE ? OR email LIKE ? ORDER BY id DESC",
            (like,like)
        ).fetchall()
    else:
        users=c.execute(f"SELECT {USER_COLUMNS} FROM users ORDER BY id DESC").fetchall()
    c.close()
    return render_template("admin.html",users=users,search_query=q)

@app.route("/admin/disable/<int:user_id>",methods=["POST"])
def admin_disable(user_id):
    require_admin()
    admin_user = current_user()

    if user_id == admin_user["id"]:
        flash("You cannot disable your own admin account.","error")
        return redirect(url_for("admin"))

    c = db()
    target = c.execute("SELECT id,name,email FROM users WHERE id=?",(user_id,)).fetchone()

    if not target:
        c.close()
        abort(404)

    c.execute("UPDATE users SET disabled=1 WHERE id=?",(user_id,))
    c.commit()
    c.close()

    audit_admin("disabled_account", user_id, f"Disabled account: {target['email']}")
    flash(f"Account for {target['name']} has been disabled.","success")
    return redirect(url_for("admin"))

@app.route("/admin/restore/<int:user_id>",methods=["POST"])
def admin_restore(user_id):
    require_admin()

    c = db()
    target = c.execute("SELECT id,name,email FROM users WHERE id=?",(user_id,)).fetchone()

    if not target:
        c.close()
        abort(404)

    c.execute("UPDATE users SET disabled=0 WHERE id=?",(user_id,))
    c.commit()
    c.close()

    audit_admin("restored_account", user_id, f"Restored account: {target['email']}")
    flash(f"Account for {target['name']} has been restored.","success")
    return redirect(url_for("admin"))

@app.route("/admin/delete/<int:user_id>",methods=["POST"])
def admin_delete(user_id):
    require_admin()
    admin_user = current_user()

    if user_id == admin_user["id"]:
        flash("You cannot delete your own admin account.","error")
        return redirect(url_for("admin"))

    c = db()
    target = c.execute("SELECT id,name,email FROM users WHERE id=?",(user_id,)).fetchone()

    if not target:
        c.close()
        abort(404)

    delete_user_rows(c, admin_user["id"], target)
    c.commit()
    c.close()

    flash(f"Account for {target['name']} was permanently deleted.","success")
    return redirect(url_for("admin"))

def delete_user_rows(c, admin_id, target):
    """Delete one account and everything it posted, and log it. The caller commits."""
    user_id = target["id"]
    c.execute(
        "INSERT INTO admin_audit_log(admin_user_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?)",
        (admin_id, "deleted_account", user_id, f"Deleted account: {target['email']}", now())
    )
    c.execute("DELETE FROM verification_tokens WHERE user_id=?",(user_id,))
    c.execute("DELETE FROM password_reset_tokens WHERE user_id=?",(user_id,))
    c.execute("DELETE FROM patient_inquiries WHERE physio_id=?",(user_id,))
    c.execute("DELETE FROM notifications WHERE user_id=?",(user_id,))
    c.execute("DELETE FROM messages WHERE sender_id=? OR receiver_id=?",(user_id,user_id))
    c.execute("DELETE FROM push_subscriptions WHERE user_id=?",(user_id,))
    c.execute("DELETE FROM connections WHERE requester_id=? OR receiver_id=?",(user_id,user_id))
    c.execute("DELETE FROM posts WHERE user_id=?",(user_id,))
    c.execute("DELETE FROM jobs WHERE user_id=?",(user_id,))
    c.execute("DELETE FROM home_visits WHERE user_id=?",(user_id,))
    c.execute("DELETE FROM events WHERE user_id=?",(user_id,))
    c.execute("DELETE FROM users WHERE id=?",(user_id,))

BULK_ACTIONS = {"verify": "verified", "disable": "disabled", "restore": "restored", "delete": "deleted"}

@app.route("/admin/bulk",methods=["POST"])
def admin_bulk():
    """Apply Verify, Disable, Restore or Delete to every profile ticked on /admin.
    Your own account and other staff accounts are always skipped."""
    require_admin()
    admin_user = current_user()
    action = request.form.get("action","")
    if action not in BULK_ACTIONS: abort(400)
    ids = []
    for raw in request.form.getlist("user_ids"):
        if raw.isdigit() and int(raw) not in ids: ids.append(int(raw))
    back = redirect(url_for("admin", q=request.form.get("q") or None))
    if not ids:
        flash("Tick at least one profile first.","error"); return back
    if action == "delete" and request.form.get("confirm_delete") != "yes":
        flash("Bulk delete was not confirmed, so nothing was deleted.","error"); return back
    c = db(); done = []; skipped = 0
    for uid in ids:
        target = c.execute("SELECT id,name,email,role FROM users WHERE id=?",(uid,)).fetchone()
        if not target: continue
        is_staff = (target["role"] or "user") in STAFF_ROLES or bool(admin_email() and (target["email"] or "").lower() == admin_email())
        if uid == admin_user["id"] or is_staff:
            skipped += 1; continue
        if action == "verify":
            c.execute("UPDATE users SET verified_physio=? WHERE id=?",(VERIFIED_BY_ADMIN,uid))
        elif action == "disable":
            c.execute("UPDATE users SET disabled=1 WHERE id=?",(uid,))
        elif action == "restore":
            c.execute("UPDATE users SET disabled=0 WHERE id=?",(uid,))
        if action == "delete":
            delete_user_rows(c, admin_user["id"], target)
        else:
            c.execute("INSERT INTO admin_audit_log(admin_user_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?)",
                      (admin_user["id"], f"bulk_{action}", uid, f"Bulk {action}: {target['email']}", now()))
        done.append(uid)
    c.commit(); c.close()
    msg = f"{len(done)} profile(s) {BULK_ACTIONS[action]}."
    if skipped: msg += f" {skipped} skipped (your own or a staff account)."
    flash(msg, "success" if done else "error")
    return back

@app.route("/admin/verify/<int:user_id>",methods=["POST"])
def admin_verify(user_id):
    require_admin()
    c=db();c.execute("UPDATE users SET verified_physio=1 WHERE id=?",(user_id,));c.commit();c.close()
    audit_admin("verified_physio", user_id, "Marked as verified physiotherapist")
    flash("Physiotherapist marked as verified.","success")
    return redirect(url_for("admin"))

def require_staff_role(allowed_roles):
    login_redirect = require_login()
    if login_redirect:
        return login_redirect

    user = current_user()
    if not user or user["role"] not in allowed_roles:
        abort(403)
    return None


@app.route("/report/<content_type>/<int:content_id>", methods=["POST"])
def submit_content_report(content_type, content_id):
    return report_content_form(content_type, content_id)


@app.route("/staff/moderation")
def staff_moderation_queue():
    gate = require_staff_role({"super_admin", "admin", "moderator"})
    if gate: return gate
    c = db()
    reports = c.execute("SELECT r.*,u.name AS reporter_name FROM content_reports r JOIN users u ON u.id=r.reporter_id WHERE r.status='pending' ORDER BY r.id DESC").fetchall()
    items = []
    for r in reports:
        items.append({"report": r, "summary": reported_content_summary(c, r["content_type"], r["content_id"]), "moderation": moderation_record(c, r["content_type"], r["content_id"])})
    hidden_rows = c.execute("SELECT * FROM content_moderation WHERE status='hidden' ORDER BY updated_at DESC").fetchall()
    hidden_items = [{"row": h, "summary": reported_content_summary(c, h["content_type"], h["content_id"])} for h in hidden_rows]
    c.close()
    return render_template("staff_moderation_queue.html", items=items, hidden_items=hidden_items)


@app.route("/staff/moderation/<int:report_id>/review", methods=["POST"])
def review_content_report(report_id):
    gate = require_staff_role({"super_admin", "admin", "moderator"})
    if gate: return gate
    actor = current_user(); action = request.form.get("action", "").strip(); reason = request.form.get("reason", "").strip()[:500]
    if action not in {"hide", "dismiss", "restore"}: abort(400)
    c = db(); report = c.execute("SELECT * FROM content_reports WHERE id=?", (report_id,)).fetchone()
    if not report:
        c.close()
        abort(404)
    if report["status"] != "pending":
        c.close()
        flash("This report has already been reviewed.", "info")
        return redirect(url_for("staff_moderation_queue"))
    if action == "restore" and actor["role"] not in {"super_admin", "admin"}:
        c.close(); abort(403)
    if action == "hide" and (not reason or len(reason) < 3):
        c.close(); flash("Please provide a reason of at least 3 characters.", "error"); return redirect(url_for("staff_moderation_queue"))
    status = "hidden" if action == "hide" else "visible" if action == "restore" else None
    if status:
        c.execute("INSERT INTO content_moderation(content_type,content_id,status,reason,action_by,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT(content_type,content_id) DO UPDATE SET status=excluded.status,reason=excluded.reason,action_by=excluded.action_by,updated_at=excluded.updated_at", (report["content_type"],report["content_id"],status,reason or action,actor["id"],now()))
    c.execute("UPDATE content_reports SET status=?,reviewed_by=?,reviewed_at=? WHERE id=?", ("reviewed" if action != "dismiss" else "dismissed",actor["id"],now(),report_id))
    c.execute("INSERT INTO moderation_actions(report_id,actor_id,content_type,content_id,action,reason,created_at) VALUES(?,?,?,?,?,?,?)", (report_id,actor["id"],report["content_type"],report["content_id"],action,reason or action,now()))
    c.commit(); c.close(); flash("Report reviewed successfully.", "success"); return redirect(url_for("staff_moderation_queue"))


@app.route("/staff/moderation/<content_type>/<int:content_id>/restore", methods=["POST"])
def restore_moderated_content(content_type, content_id):
    gate = require_staff_role({"super_admin", "admin"})
    if gate: return gate
    if content_type not in REPORTABLE_TYPES: abort(400)
    actor=current_user(); c=db()
    row=c.execute("SELECT id FROM content_moderation WHERE content_type=? AND content_id=? AND status='hidden'",(content_type,content_id)).fetchone()
    if not row: c.close(); abort(404)
    c.execute("UPDATE content_moderation SET status='visible',reason=?,action_by=?,updated_at=? WHERE content_type=? AND content_id=?",("Restored by staff",actor["id"],now(),content_type,content_id))
    c.execute("INSERT INTO moderation_actions(report_id,actor_id,content_type,content_id,action,reason,created_at) VALUES(NULL,?,?,?,?,?,?)",(actor["id"],content_type,content_id,"restore","Restored by staff",now()))
    c.commit(); c.close(); flash("Content restored successfully.","success"); return redirect(url_for("staff_moderation_queue"))


@app.route("/staff/moderation/history")
def staff_moderation_history():
    gate = require_staff_role({"super_admin", "admin"})
    if gate: return gate
    c=db(); rows=c.execute("SELECT a.*,u.name AS actor_name FROM moderation_actions a JOIN users u ON u.id=a.actor_id ORDER BY a.id DESC LIMIT 200").fetchall(); c.close()
    return render_template("staff_moderation_history.html", actions=rows)


@app.route("/staff/admin")
def staff_admin_dashboard():
    gate = require_staff_role({"super_admin", "admin"})
    if gate:
        return gate
    user = current_user()
    c=db(); pending=c.execute("SELECT COUNT(*) AS n FROM content_reports WHERE status='pending'").fetchone()["n"]; hidden=c.execute("SELECT COUNT(*) AS n FROM content_moderation WHERE status='hidden'").fetchone()["n"]; c.close()
    return render_template("staff_admin_dashboard.html", staff_role=user["role"], pending_reports=pending, hidden_content=hidden)


@app.route("/staff/moderator")
def staff_moderator_dashboard():
    gate = require_staff_role({"super_admin", "admin", "moderator"})
    if gate:
        return gate
    user = current_user()
    c=db(); pending=c.execute("SELECT COUNT(*) AS n FROM content_reports WHERE status='pending'").fetchone()["n"]; c.close()
    return render_template("staff_moderator_dashboard.html", staff_role=user["role"], pending_reports=pending)


@app.route("/about")
def about():return render_template("about.html")

@app.route("/privacy")
def privacy():return render_template("privacy.html")

@app.route("/terms")
def terms():return render_template("terms.html")

@app.route("/resend-verification", methods=["GET", "POST"])
def resend_verification():
    if request.method == "POST":
        if not rate_limit("resend-verification:" + client_ip(), 5, 3600):
            flash("Too many requests. Please wait and try again later.", "error")
            return redirect(url_for("resend_verification"))
        email = request.form.get("email", "").strip().lower()
        if email:
            c = db()
            u = c.execute("SELECT id, name, email, verified_email FROM users WHERE email=?", (email,)).fetchone()
            if u and not u["verified_email"] and rate_limit("resend-verification-user:" + str(u["id"]), 3, 3600):
                c.execute("DELETE FROM verification_tokens WHERE user_id=?", (u["id"],))
                token = make_token(); expires = (datetime.utcnow() + timedelta(hours=24)).isoformat()
                c.execute("INSERT INTO verification_tokens(user_id,token,expires_at) VALUES(?,?,?)", (u["id"], token, expires))
                c.commit(); c.close()
                link = verification_link(token)
                try:
                    send_email(u["email"], "Verify your Indian Physios account", f"Hello {u['name']},\n\nVerify your email by opening this link:\n{link}\n\nThis link expires in 24 hours.")
                except Exception as e:
                    app.logger.exception(e)
            else:
                c.close()
        flash("If that account exists and is not verified yet, a new verification link has been sent.", "success")
        return redirect(url_for("login"))
    return render_template("resend_verification.html")


# --- Weekly email digest ----------------------------------------------------
# Every Monday morning a scheduler calls /cron/weekly-digest (or runs `flask --app app send-weekly-digest`)
# and each verified member who hasn't unsubscribed gets one short email about the past week.
DIGEST_PUBLIC_URL = "https://indianphysios.onrender.com"
DIGEST_RESEND_GAP = timedelta(days=6)  # a second call in the same week sends nothing new
_digest_lock = threading.Lock()

def digest_base_url():
    # Emails are read long after the request that sent them, so always link to the public address.
    return APP_BASE_URL or DIGEST_PUBLIC_URL

def digest_max_per_run():
    # Brevo's free plan allows 300 emails a day, and sign-up emails need some of that.
    try: return max(1, int(os.environ.get("DIGEST_MAX_PER_RUN", "250")))
    except ValueError: return 250

def _digest_serializer():
    from itsdangerous import URLSafeSerializer
    return URLSafeSerializer(app.secret_key, salt="weekly-digest-unsubscribe")

def digest_unsubscribe_token(user_id):
    return _digest_serializer().dumps(int(user_id))

def digest_user_from_token(token):
    from itsdangerous import BadSignature
    try: uid = int(_digest_serializer().loads(token))
    except (BadSignature, ValueError, TypeError): return None
    c = db(); u = c.execute("SELECT id,name,email,email_digest FROM users WHERE id=?", (uid,)).fetchone(); c.close()
    return dict(u) if u else None

def mask_email(email):
    name, _, domain = (email or "").partition("@")
    return (name[:2] + "•••@" + domain) if domain else ""

def digest_week_stats(since=None):
    since = since or (datetime.utcnow() - timedelta(days=7))
    since_s = since.isoformat(timespec="seconds")
    staff = admin_email()
    c = db()
    try:
        members = c.execute(
            "SELECT city FROM users WHERE created_at>=? AND verified_email=1 AND COALESCE(disabled,0)=0 "
            "AND COALESCE(role,'user')='user' AND LOWER(email)<>?", (since_s, staff)).fetchall()
        jobs = c.execute(
            "SELECT jobs.title, jobs.organization, jobs.city FROM jobs LEFT JOIN content_moderation cm "
            "ON cm.content_type='job' AND cm.content_id=jobs.id WHERE jobs.created_at>=? "
            "AND COALESCE(cm.status,'visible')='visible' ORDER BY jobs.id DESC", (since_s,)).fetchall()
    finally:
        c.close()
    # Show where new members are from, never who they are: being named needs their consent.
    counts = {}
    for row in members:
        city = (row["city"] or "").strip().title()
        if city: counts[city] = counts.get(city, 0) + 1
    top = sorted(counts, key=lambda k: (-counts[k], k))[:4]
    if len(top) > 1: cities = ", ".join(top[:-1]) + " and " + top[-1]
    else: cities = top[0] if top else ""
    return {"since": since, "new_physios": len(members), "cities": cities,
            "jobs": [dict(j) for j in jobs[:5]], "jobs_total": len(jobs)}

def digest_subject(stats):
    parts = []
    if stats["new_physios"]: parts.append(f"{stats['new_physios']} new physio{'' if stats['new_physios']==1 else 's'}")
    if stats["jobs_total"]: parts.append(f"{stats['jobs_total']} new job{'' if stats['jobs_total']==1 else 's'}")
    return "Your week on Indian Physios" + (": " + " and ".join(parts) if parts else "")

def build_digest_email(user, stats):
    base = digest_base_url()
    first_name = (user.get("name") or "there").split()[0]
    end = datetime.utcnow() + timedelta(hours=5, minutes=30)
    start = stats["since"] + timedelta(hours=5, minutes=30)
    week_label = f"{start.day} {start:%b} – {end.day} {end:%b %Y}"
    n, j = stats["new_physios"], stats["jobs_total"]
    if n or j:
        intro = "Here's what happened in the Indian Physios community this week."
    else:
        intro = "It was a quiet week. A complete profile and a quick share with colleagues help the community grow."
    unsubscribe_url = f"{base}/email/unsubscribe/{digest_unsubscribe_token(user['id'])}"
    ctx = {"first_name": first_name, "week_label": week_label, "intro": intro, "new_physios": n,
           "cities": stats["cities"], "jobs": stats["jobs"], "jobs_total": j,
           "home_url": f"{base}/", "jobs_url": f"{base}/jobs", "cta_url": f"{base}/jobs" if j else f"{base}/dashboard",
           "cta_label": "See the new jobs" if j else "Visit Indian Physios",
           "invite_url": f"{base}/register?ref={user['id']}", "unsubscribe_url": unsubscribe_url,
           "subject": digest_subject(stats),
           "preheader": f"{n} new physio{'' if n==1 else 's'} and {j} new job{'' if j==1 else 's'} this week."}
    html = app.jinja_env.get_template("email/weekly_digest.html").render(**ctx)
    lines = [f"Hi {first_name},", "", intro, "",
             f"New physios joined: {n}" + (f" (from {stats['cities']})" if stats["cities"] else ""),
             f"New job posts: {j}"]
    for job in stats["jobs"]: lines.append(f"  - {job['title']}, {job['organization']}, {job['city']}")
    lines += ["", f"{ctx['cta_label']}: {ctx['cta_url']}", "",
              f"Unsubscribe from the weekly digest: {unsubscribe_url}"]
    headers = {"List-Unsubscribe": f"<{unsubscribe_url}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
    return ctx["subject"], "\n".join(lines), html, headers

def send_weekly_digest(dry_run=False, only_email=None, limit=None):
    """Send this week's digest. Returns a summary dict. only_email sends a test to one account
    and does not count as that member's weekly email."""
    if not _digest_lock.acquire(blocking=False):
        return {"status": "already_running"}
    try:
        stats = digest_week_stats()
        cutoff = (datetime.utcnow() - DIGEST_RESEND_GAP).isoformat(timespec="seconds")
        c = db()
        try:
            if only_email:
                rows = c.execute("SELECT id,name,email FROM users WHERE LOWER(email)=?", (only_email.strip().lower(),)).fetchall()
            else:
                rows = c.execute(
                    "SELECT id,name,email FROM users WHERE verified_email=1 AND COALESCE(disabled,0)=0 "
                    "AND COALESCE(email_digest,1)=1 AND (digest_sent_at IS NULL OR digest_sent_at<?) ORDER BY id",
                    (cutoff,)).fetchall()
        finally:
            c.close()  # this runs in a background thread, where nothing else would return the connection
        rows = [dict(r) for r in rows]
        cap = limit or digest_max_per_run()
        batch, left_over = rows[:cap], max(0, len(rows) - cap)
        summary = {"status": "dry_run" if dry_run else "done", "subject": digest_subject(stats),
                   "new_physios": stats["new_physios"], "new_jobs": stats["jobs_total"],
                   "recipients": len(batch), "deferred": left_over, "sent": 0, "failed": 0}
        if dry_run:
            return summary
        for user in batch:
            subject, text, html, headers = build_digest_email(user, stats)
            try:
                send_email(user["email"], subject, text, html=html, headers=headers)
            except Exception:
                summary["failed"] += 1
                app.logger.exception("Weekly digest failed for user %s", user["id"])
                continue
            summary["sent"] += 1
            if not only_email:
                c = db()
                try: c.execute("UPDATE users SET digest_sent_at=? WHERE id=?", (now(), user["id"])); c.commit()
                finally: c.close()
            time.sleep(0.2)  # stay well under Brevo's rate limits
        app.logger.warning("Weekly digest: %s", summary)
        return summary
    finally:
        _digest_lock.release()

@app.cli.command("send-weekly-digest")
@click.option("--dry-run", is_flag=True, help="Count recipients and this week's numbers without sending.")
@click.option("--to", "to", default=None, help="Send a test to this one account's email only.")
def send_weekly_digest_command(dry_run, to):
    """Send the weekly email digest to every verified member who hasn't unsubscribed."""
    click.echo(json.dumps(send_weekly_digest(dry_run=dry_run, only_email=to)))

@app.route("/cron/weekly-digest", methods=["GET", "POST"])
def cron_weekly_digest():
    secret_value = os.environ.get("CRON_SECRET", "").strip()
    if not secret_value:
        abort(404)
    auth = request.headers.get("Authorization", "")
    given = auth[7:].strip() if auth.lower().startswith("bearer ") else (request.headers.get("X-Cron-Token") or request.args.get("token") or "")
    if not given or not secrets.compare_digest(given.encode(), secret_value.encode()):
        abort(403)
    dry_run = request.args.get("dry_run") == "1"
    only_email = request.args.get("to") or None
    if dry_run or only_email or request.args.get("wait") == "1":
        return jsonify(send_weekly_digest(dry_run=dry_run, only_email=only_email))
    if request.method != "POST":
        return jsonify({"error": "Use POST to send the digest, or add ?dry_run=1 to preview."}), 405
    # Sending can take longer than a web request may run, so it carries on in the background.
    run_in_background(send_weekly_digest)
    return jsonify({"status": "started"}), 202

@app.route("/email/unsubscribe/<token>", methods=["GET", "POST"])
def digest_unsubscribe(token):
    user = digest_user_from_token(token)
    if request.method == "POST" and user:
        # Mail apps send "List-Unsubscribe=One-Click"; the page's own buttons send action=off/on.
        turn_on = request.form.get("action") == "on"
        c = db(); c.execute("UPDATE users SET email_digest=? WHERE id=?", (1 if turn_on else 0, user["id"])); c.commit(); c.close()
        if request.form.get("List-Unsubscribe") == "One-Click":
            return "", 200
        flash("The weekly digest is back on." if turn_on else "You've been unsubscribed from the weekly digest.", "success")
        return redirect(url_for("digest_unsubscribe", token=token))
    return render_template("digest_unsubscribe.html", user=user, masked_email=mask_email(user["email"]) if user else ""), (200 if user else 404)

@app.route("/admin/digest-preview")
def admin_digest_preview():
    require_admin()
    _, _, html, _ = build_digest_email(current_user(), digest_week_stats())
    return html

@app.route("/favicon.ico")
def favicon():
    return redirect(url_for("static", filename="favicon.svg"), code=301)

@app.route("/robots.txt")
def robots_txt():
    base = public_base_url()
    body = "User-agent: *\nDisallow: /admin\nDisallow: /staff/\nDisallow: /media/\nDisallow: /patient-message/\nSitemap: " + base + "/sitemap.xml\n"
    return app.response_class(body, mimetype="text/plain")

@app.route("/google1df5e6ed6658f443.html")
def google_site_verification():
    # Google Search Console ownership check for indianphysios.onrender.com
    return app.response_class("google-site-verification: google1df5e6ed6658f443.html", mimetype="text/html")

@app.route("/sitemap.xml")
def sitemap_xml():
    base = public_base_url()
    pages = ["/", "/about", "/find-physio", "/physiotherapists", "/register", "/login", "/privacy", "/terms"]
    pages += [url_for("city_page", slug=c["slug"]) for c in CITIES]
    urls = "".join(f"<url><loc>{base}{p}</loc></url>" for p in pages)
    body = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'
    return app.response_class(body, mimetype="application/xml")

@app.errorhandler(403)
def forbidden(e):
    return render_template("error.html", code=403, title="Access denied", message="You don't have permission to open this page."), 403

@app.errorhandler(404)
def not_found(e):
    return render_template("error.html", code=404, title="Page not found", message="The page you were looking for doesn't exist or has moved."), 404

@app.errorhandler(500)
def server_error(e):
    return render_template("error.html", code=500, title="Something went wrong", message="Please try again in a moment."), 500

init_db()
_starting_up = False

if __name__=="__main__":
    app.run(host="127.0.0.1",port=PORT,debug=False)
