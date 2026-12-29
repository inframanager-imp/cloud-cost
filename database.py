import sqlite3
import os
import json
import re
import hashlib
import secrets
from datetime import datetime

DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "azure_costs.db"))

# DB_ENGINE selects the data layer: "sqlite" (default, unchanged legacy path)
# or "postgres" (in-progress migration — see feature/postgres-migration branch).
# Defaulting to sqlite means nothing about prod's behavior changes until this
# is explicitly flipped in that environment's .env.
DB_ENGINE  = os.environ.get("DB_ENGINE", "sqlite").strip().lower()
DB_HOST    = os.environ.get("DB_HOST", "")
DB_PORT    = os.environ.get("DB_PORT", "5432")
DB_NAME    = os.environ.get("DB_NAME", "finops_cost")
DB_USER    = os.environ.get("DB_USER", "")
DB_PASSWORD = os.environ.get("DB_PASSWORD", "")

_QMARK_RE = re.compile(r"\?")
_IS_QMARK_RE = re.compile(r"\bIS\s+\?")


def _translate_sql(sql):
    """Escape literal `%` (e.g. LIKE 'Create%' wildcards — 27+ sites across
    the codebase) before substituting `?` placeholders with `%s`. psycopg2
    uses Python's %-style string formatting for parameter substitution, so
    any other literal `%` in the query text is otherwise misread as its own
    format specifier, raising `IndexError: list index out of range` from
    deep inside psycopg2 the moment the substitution count doesn't match.

    Also rewrites `col IS ?` (23+ sites, mostly `tenant_id IS ?`) to
    `col IS NOT DISTINCT FROM ?`. SQLite's IS is a NULL-safe equality
    operator that works against any value, not just NULL/TRUE/FALSE — this
    codebase relies on that to match both a real tenant_id and legacy NULL
    rows with one placeholder. Standard SQL (and Postgres) only allows IS
    against NULL/TRUE/FALSE, so `tenant_id IS ?` with a non-null param is a
    syntax error there; IS NOT DISTINCT FROM is Postgres's exact equivalent
    of SQLite's IS semantics for arbitrary values."""
    if DB_ENGINE == "postgres":
        sql = _IS_QMARK_RE.sub("IS NOT DISTINCT FROM ?", sql)
    return _QMARK_RE.sub("%s", sql.replace("%", "%%"))


class _PGCursorCompat:
    """Wraps a psycopg2 cursor so it accepts SQLite's `?` placeholders (used
    ~1,300 times across the codebase) instead of requiring every call site to
    be rewritten to `%s` up front. Also emulates sqlite3's `.lastrowid`
    (psycopg2 has no equivalent after a plain INSERT) via `SELECT lastval()`,
    which returns the most recent value obtained from any sequence in this
    session — correct as long as `.lastrowid` is read immediately after the
    INSERT that generated it, which is the pattern used everywhere here.

    Also auto-rolls-back the parent connection when a statement fails. In
    SQLite each statement is independent, so this codebase has many
    `try: conn.execute(...) except Exception: <fallback>` sites that swallow
    a bad query and move on — harmless there, but in Postgres one failed
    statement poisons the *whole transaction* until ROLLBACK, silently
    breaking every subsequent query on that connection for the rest of the
    request. Rolling back here on failure keeps the connection usable after
    a caught exception, matching SQLite's forgiving per-statement behavior
    instead of requiring every one of those sites to be found and fixed."""

    def __init__(self, cursor, conn=None):
        self._cur = cursor
        self._conn = conn
        self._executemany_count = None

    def execute(self, sql, params=()):
        self._executemany_count = None
        try:
            self._cur.execute(_translate_sql(sql), params)
        except Exception:
            if self._conn is not None:
                self._conn.rollback()
            raise
        return self

    def executemany(self, sql, seq_of_params):
        # Plain psycopg2 executemany() sends one statement per network round
        # trip — fine for SQLite (a local file, no round trip at all) but
        # brutally slow for Postgres over the network: a multi-thousand-row
        # cost_data sync took minutes instead of seconds against the real
        # remote database in testing. execute_batch() pipelines many rows
        # per round trip with the exact same sql/params shape, no call sites
        # need to change.
        seq_of_params = list(seq_of_params)
        try:
            if DB_ENGINE == "postgres":
                import psycopg2.extras
                psycopg2.extras.execute_batch(self._cur, _translate_sql(sql), seq_of_params, page_size=500)
                # execute_batch() doesn't keep an accurate cursor.rowcount
                # across pages (only the last page) — for a plain INSERT
                # (the dominant case here) every param row becomes one row,
                # so len() is the correct count; ON CONFLICT DO NOTHING sites
                # may overcount by however many rows were skipped as
                # duplicates, an acceptable trade for status/progress numbers.
                self._executemany_count = len(seq_of_params)
            else:
                self._cur.executemany(_translate_sql(sql), seq_of_params)
        except Exception:
            if self._conn is not None:
                self._conn.rollback()
            raise
        return self

    @property
    def lastrowid(self):
        self._cur.execute("SELECT lastval()")
        return self._cur.fetchone()[0]

    @property
    def rowcount(self):
        if self._executemany_count is not None:
            return self._executemany_count
        return self._cur.rowcount

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    def fetchmany(self, size=None):
        return self._cur.fetchmany(size) if size is not None else self._cur.fetchmany()

    def __iter__(self):
        return iter(self._cur)

    def close(self):
        self._cur.close()


class _PGConnCompat:
    """Wraps a psycopg2 connection so `conn.execute(sql, params)` works like
    sqlite3.Connection's shorthand (used ~490 times across the codebase,
    which plain psycopg2 connections don't support — only cursors do)."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        cur = _PGCursorCompat(self._conn.cursor(), self._conn)
        cur.execute(sql, params)
        return cur

    def executemany(self, sql, seq_of_params):
        cur = _PGCursorCompat(self._conn.cursor(), self._conn)
        cur.executemany(sql, seq_of_params)
        return cur

    def cursor(self):
        return _PGCursorCompat(self._conn.cursor(), self._conn)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


_PG_NUMERIC_OID = 1700  # psycopg2 decodes `numeric` columns to Decimal by default
_pg_numeric_registered = False


def _register_pg_numeric_as_float():
    """Make `numeric` columns decode to Python float instead of Decimal.
    SQLite's REAL (used for the same cost/amount columns) already returns
    plain floats, and this codebase does float arithmetic on those values
    throughout — Decimal doesn't mix with float in Python (`Decimal * 0.15`
    raises TypeError), so without this every one of those call sites would
    need converting individually. float64 has ~15-17 significant digits,
    same precision Python already uses for these values everywhere else."""
    global _pg_numeric_registered
    if _pg_numeric_registered:
        return
    import psycopg2
    float_type = psycopg2.extensions.new_type(
        (_PG_NUMERIC_OID,), "NUMERIC_AS_FLOAT",
        lambda value, curs: float(value) if value is not None else None,
    )
    psycopg2.extensions.register_type(float_type)
    _pg_numeric_registered = True


def _get_pg_db():
    import psycopg2
    import psycopg2.extras
    _register_pg_numeric_as_float()
    conn = psycopg2.connect(
        host=DB_HOST, port=DB_PORT, dbname=DB_NAME, user=DB_USER, password=DB_PASSWORD,
        cursor_factory=psycopg2.extras.DictCursor,  # supports both row["col"] and row[0], matching sqlite3.Row
    )
    return _PGConnCompat(conn)


def get_db():
    if DB_ENGINE == "postgres":
        return _get_pg_db()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA cache_size=-10000")   # 10 MB page cache
    conn.execute("PRAGMA temp_store=MEMORY")   # temp tables in RAM
    conn.execute("PRAGMA synchronous=NORMAL")  # faster writes, still safe
    return conn


# ─── Dialect-aware SQL fragments ───────────────────────────────────────────
# SQLite-only date functions (strftime/date('now',...)) used throughout the
# raw-SQL layer. Each returns the exact original SQLite expression when
# DB_ENGINE=sqlite (zero behavior change there) and a Postgres equivalent
# when DB_ENGINE=postgres, so call sites don't need per-engine branching.

def _not_guid_prefix_expr(col):
    """True when `col` does NOT start with an 8-hex-char GUID segment
    followed by a dash. SQLite's GLOB (Unix shell-style patterns) has no
    Postgres equivalent by that name — Postgres's POSIX regex `!~` operator
    covers the same case cleanly."""
    if DB_ENGINE == "postgres":
        return f"{col} !~ '^[0-9a-fA-F]{{8}}-'"
    return (
        f"{col} NOT GLOB "
        "'[0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F]-*'"
    )


def _display_resource_sort_expr():
    """Sort key matching what the Resource column actually DISPLAYS.

    The grid rewrites resource_name before showing it, so sorting the raw
    column looked broken to users:
      - reservations show "Reservation — <service>" but store a bare GUID, so
        they scattered through the alphabet (1312ab43…, bcc22488…);
      - AWS rows show the last ARN segment ("caprod") but store the full ARN,
        so every AWS resource collapsed under "arn:…" in sort order.
    This mirrors that display logic so A-Z means what it looks like it means.
    Postgres gets the exact expression; SQLite has no regexp_replace, so it
    falls back to the raw column (correct ordering, just not ARN-aware).
    """
    if DB_ENGINE == "postgres":
        return (
            "CASE "
            "WHEN LOWER(COALESCE(resource_type,'')) LIKE '%reservation%' "
            "  THEN 'Reservation - ' || COALESCE(service_name,'') "
            "WHEN COALESCE(resource_name,'') LIKE 'arn:%' "
            "  THEN regexp_replace(resource_name, '^.*[/:]', '') "
            "ELSE COALESCE(resource_name,'') END"
        )
    return "COALESCE(resource_name,'')"


def _nocase_order_expr(col):
    """Case-insensitive ORDER BY term. SQLite's COLLATE NOCASE has no
    built-in Postgres equivalent (Postgres collations are locale/ICU-based,
    not simple ASCII case-folding) — LOWER() sorts the same way here."""
    if DB_ENGINE == "postgres":
        return f"LOWER({col})"
    return f"{col} COLLATE NOCASE"


def _last_insert_id_sql():
    """Raw-SQL form of 'get the last auto-increment id' — used at a couple of
    call sites that query it directly instead of reading cursor.lastrowid.
    Postgres has no last_insert_rowid(); lastval() is the equivalent (same
    function _PGCursorCompat.lastrowid already uses internally)."""
    if DB_ENGINE == "postgres":
        return "SELECT lastval()"
    return "SELECT last_insert_rowid()"


def _insert_ignore_single_col_sql(table, col):
    """'INSERT this row if it doesn't already exist' for a single-column
    insert keyed on a unique column — the seed-a-default-row-per-tenant
    pattern used by email_settings/integration_settings. Postgres has no
    INSERT OR IGNORE; ON CONFLICT DO NOTHING is the equivalent."""
    if DB_ENGINE == "postgres":
        return f"INSERT INTO {table} ({col}) VALUES (?) ON CONFLICT ({col}) DO NOTHING"
    return f"INSERT OR IGNORE INTO {table} ({col}) VALUES (?)"


def _insert_replace_sql(table, cols, conflict_cols):
    """'INSERT this row, replacing any existing row with the same key' — the
    upsert pattern used by cache/dedup tables (caller_names, cursor_users,
    etc). Postgres has no INSERT OR REPLACE; ON CONFLICT (...) DO UPDATE is
    the equivalent. conflict_cols may be a single column name or a tuple for
    a composite unique constraint (e.g. cursor_users' (tenant_id, user_id))."""
    col_list = ", ".join(cols)
    placeholders = ", ".join(["?"] * len(cols))
    if DB_ENGINE == "postgres":
        if isinstance(conflict_cols, str):
            conflict_cols = (conflict_cols,)
        conflict_sql = ", ".join(conflict_cols)
        update_cols = [c for c in cols if c not in conflict_cols]
        set_sql = ", ".join(f"{c}=EXCLUDED.{c}" for c in update_cols)
        return f"INSERT INTO {table} ({col_list}) VALUES ({placeholders}) ON CONFLICT ({conflict_sql}) DO UPDATE SET {set_sql}"
    return f"INSERT OR REPLACE INTO {table} ({col_list}) VALUES ({placeholders})"


def _group_concat_expr(expr, distinct=True):
    """Comma-join an aggregate expression's values. SQLite's GROUP_CONCAT
    has no Postgres equivalent — Postgres uses STRING_AGG(expr, sep), which
    (unlike GROUP_CONCAT) requires the separator argument explicitly."""
    d = "DISTINCT " if distinct else ""
    if DB_ENGINE == "postgres":
        return f"STRING_AGG({d}{expr}, ',')"
    return f"GROUP_CONCAT({d}{expr})"


def _month_group_expr(col="date"):
    """'YYYY-MM' string for a date column, for GROUP BY / SELECT."""
    if DB_ENGINE == "postgres":
        return f"to_char({col}::date, 'YYYY-MM')"
    return f"strftime('%Y-%m', {col})"


def _week_group_expr(col="date"):
    """'YYYY-Www' string for a date column. Note: uses ISO week numbering on
    Postgres vs SQLite's %W (Monday-first, non-ISO) — labels can differ by
    one at year boundaries; acceptable for a display grouping key."""
    if DB_ENGINE == "postgres":
        return f"to_char({col}::date, 'IYYY-\"W\"IW')"
    return f"strftime('%Y-W%W', {col})"


def _dow_expr(col):
    """Day of week as an int, 0=Sunday..6=Saturday on both engines."""
    if DB_ENGINE == "postgres":
        return f"EXTRACT(DOW FROM {col}::timestamp)::int"
    return f"CAST(strftime('%w', {col}) AS INTEGER)"


def _hour_expr(col):
    """Hour of day as an int, 0-23."""
    if DB_ENGINE == "postgres":
        return f"EXTRACT(HOUR FROM {col}::timestamp)::int"
    return f"CAST(strftime('%H', {col}) AS INTEGER)"


def _now_minus_days_expr(days):
    """Timestamp `days` days before now, as text formatted the same way as
    SQLite's `datetime()` ('YYYY-MM-DD HH:MM:SS') — timestamp columns like
    budget_alerts.triggered_at are stored as TEXT on both engines."""
    if DB_ENGINE == "postgres":
        return f"to_char(CURRENT_TIMESTAMP - INTERVAL '{days} days', 'YYYY-MM-DD HH24:MI:SS')"
    return f"datetime('now','-{days} days')"


def _date_cast_expr(col):
    """Cast a timestamp column down to a plain date. SQLite's DATE() has no
    direct Postgres equivalent — Postgres uses a `::date` cast instead."""
    if DB_ENGINE == "postgres":
        return f"{col}::date"
    return f"DATE({col})"


def _month_start_expr(months_back=0):
    """Date of the 1st of the current month, or `months_back` months earlier,
    as text — `date`/`cost_data.date` etc. are stored as ISO 'YYYY-MM-DD'
    TEXT columns throughout this schema (on both engines), and ISO date
    strings sort identically as text or as a real date, so comparisons
    against them need a text value, not Postgres's native `date` type."""
    if DB_ENGINE == "postgres":
        if months_back == 0:
            return "date_trunc('month', CURRENT_DATE)::text"
        return f"(date_trunc('month', CURRENT_DATE) - INTERVAL '{months_back} months')::text"
    if months_back == 0:
        return "date('now', 'start of month')"
    return f"date('now', 'start of month', '-{months_back} month')"


def init_db():
    if DB_ENGINE == "postgres":
        # Schema was already provisioned by the one-time pgloader migration
        # (see feature/postgres-migration). Everything below this point is
        # SQLite-dialect DDL (AUTOINCREMENT, the ALTER-TABLE-ADD-COLUMN
        # migration idiom, the table-rebuild-for-CHECK-constraint-change
        # workarounds) that hasn't been ported yet — TODO for the next pass
        # of this migration, tracked separately from today's get_db() work.
        return
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS cost_data (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            resource_group TEXT,
            service_name TEXT,
            resource_type TEXT,
            resource_name TEXT,
            meter_category TEXT,
            meter_subcategory TEXT,
            cost REAL NOT NULL DEFAULT 0,
            currency TEXT DEFAULT 'USD',
            subscription_id TEXT,
            tags TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sync_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sync_start TEXT NOT NULL,
            sync_end TEXT,
            status TEXT DEFAULT 'running',
            records_fetched INTEGER DEFAULT 0,
            date_from TEXT,
            date_to TEXT,
            error_message TEXT,
            tenant_id INTEGER,
            triggered_by TEXT DEFAULT 'manual'
        )
    """)

    # Migration: add tenant_id to sync_log if missing (NULL = global/system sync)
    try:
        cursor.execute("SELECT tenant_id FROM sync_log LIMIT 1")
    except Exception:
        cursor.execute("ALTER TABLE sync_log ADD COLUMN tenant_id INTEGER")
        print("[DB] Migrated sync_log: added tenant_id column")

    # Migration: add triggered_by to sync_log if missing
    try:
        cursor.execute("SELECT triggered_by FROM sync_log LIMIT 1")
    except Exception:
        cursor.execute("ALTER TABLE sync_log ADD COLUMN triggered_by TEXT DEFAULT 'manual'")
        print("[DB] Migrated sync_log: added triggered_by column")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS subscriptions (
            subscription_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            state TEXT DEFAULT 'Enabled',
            enabled INTEGER DEFAULT 1,
            last_cost_sync TEXT,
            last_activity_sync TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS caller_names (
            caller_id TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS aws_resource_names (
            resource_id TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            provider_id TEXT,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS activity_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT UNIQUE,
            subscription_id TEXT,
            timestamp TEXT NOT NULL,
            caller TEXT,
            operation TEXT,
            operation_name TEXT,
            resource_group TEXT,
            resource_type TEXT,
            resource_name TEXT,
            resource_id TEXT,
            status TEXT,
            level TEXT,
            category TEXT,
            description TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Migration: add columns to activity_logs if missing
    for col, ddl in [
        ("subscription_id", "ALTER TABLE activity_logs ADD COLUMN subscription_id TEXT"),
        ("cloud_provider",  "ALTER TABLE activity_logs ADD COLUMN cloud_provider TEXT DEFAULT 'azure'"),
    ]:
        try:
            cursor.execute(f"SELECT {col} FROM activity_logs LIMIT 1")
        except Exception:
            cursor.execute(ddl)
            print(f"[DB] Migrated activity_logs: added {col} column")

    # Indexes for fast searching
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cost_date ON cost_data(date)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cost_rg ON cost_data(resource_group)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cost_service ON cost_data(service_name)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cost_resource_type ON cost_data(resource_type)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cost_meter ON cost_data(meter_category)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cost_sub ON cost_data(subscription_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_activity_ts ON activity_logs(timestamp)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_activity_caller ON activity_logs(caller)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_activity_rg ON activity_logs(resource_group)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_activity_status ON activity_logs(status)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_activity_sub ON activity_logs(subscription_id)")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS saved_filters (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            filters TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            tenant_id INTEGER DEFAULT 1
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS email_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            smtp_host TEXT DEFAULT '',
            smtp_port INTEGER DEFAULT 587,
            smtp_user TEXT DEFAULT '',
            smtp_password TEXT DEFAULT '',
            smtp_from TEXT DEFAULT '',
            smtp_use_tls INTEGER DEFAULT 1,
            recipients TEXT DEFAULT '',
            schedule TEXT DEFAULT 'weekly',
            schedule_day INTEGER DEFAULT 1,
            schedule_hour INTEGER DEFAULT 8,
            report_date_range TEXT DEFAULT 'this_month',
            report_date_from TEXT DEFAULT '',
            report_date_to TEXT DEFAULT '',
            report_sections TEXT DEFAULT '["summary","subscriptions","top_services","top_rgs","trend"]',
            enabled INTEGER DEFAULT 0,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Migration: add any missing email_settings columns (safe to run repeatedly)
    # Note: SQLite ALTER TABLE cannot use CURRENT_TIMESTAMP as default, use '' for updated_at
    for col, ddl in [
        ("smtp_host",            "ALTER TABLE email_settings ADD COLUMN smtp_host TEXT DEFAULT ''"),
        ("smtp_port",            "ALTER TABLE email_settings ADD COLUMN smtp_port INTEGER DEFAULT 587"),
        ("smtp_user",            "ALTER TABLE email_settings ADD COLUMN smtp_user TEXT DEFAULT ''"),
        ("smtp_password",        "ALTER TABLE email_settings ADD COLUMN smtp_password TEXT DEFAULT ''"),
        ("smtp_from",            "ALTER TABLE email_settings ADD COLUMN smtp_from TEXT DEFAULT ''"),
        ("smtp_use_tls",         "ALTER TABLE email_settings ADD COLUMN smtp_use_tls INTEGER DEFAULT 1"),
        ("recipients",           "ALTER TABLE email_settings ADD COLUMN recipients TEXT DEFAULT ''"),
        ("schedule",             "ALTER TABLE email_settings ADD COLUMN schedule TEXT DEFAULT 'weekly'"),
        ("schedule_day",         "ALTER TABLE email_settings ADD COLUMN schedule_day INTEGER DEFAULT 1"),
        ("schedule_hour",        "ALTER TABLE email_settings ADD COLUMN schedule_hour INTEGER DEFAULT 8"),
        ("schedule_minute",      "ALTER TABLE email_settings ADD COLUMN schedule_minute INTEGER DEFAULT 0"),
        ("schedule_tz",          "ALTER TABLE email_settings ADD COLUMN schedule_tz TEXT DEFAULT 'UTC'"),
        ("enabled",              "ALTER TABLE email_settings ADD COLUMN enabled INTEGER DEFAULT 0"),
        ("updated_at",           "ALTER TABLE email_settings ADD COLUMN updated_at TEXT DEFAULT ''"),
        ("report_sections",      "ALTER TABLE email_settings ADD COLUMN report_sections TEXT DEFAULT '[\"summary\",\"subscriptions\",\"top_services\",\"top_rgs\",\"trend\"]'"),
        ("report_date_range",    "ALTER TABLE email_settings ADD COLUMN report_date_range TEXT DEFAULT 'this_month'"),
        ("report_date_from",     "ALTER TABLE email_settings ADD COLUMN report_date_from TEXT DEFAULT ''"),
        ("report_date_to",       "ALTER TABLE email_settings ADD COLUMN report_date_to TEXT DEFAULT ''"),
        ("report_cloud_provider","ALTER TABLE email_settings ADD COLUMN report_cloud_provider TEXT DEFAULT ''"),
    ]:
        try:
            cursor.execute(f"SELECT {col} FROM email_settings LIMIT 1")
        except Exception:
            try:
                cursor.execute(ddl)
                print(f"[DB] Migrated email_settings: added {col} column")
            except Exception as e2:
                print(f"[DB] email_settings migration skipped {col}: {e2}")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS email_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sent_at TEXT DEFAULT CURRENT_TIMESTAMP,
            recipients TEXT,
            subject TEXT,
            status TEXT DEFAULT 'sent',
            error TEXT,
            report_type TEXT DEFAULT 'scheduled'
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS custom_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            recipients TEXT DEFAULT '',
            filters TEXT NOT NULL DEFAULT '{}',
            sections TEXT NOT NULL DEFAULT '["summary","by_service","by_rg","trend"]',
            schedule TEXT DEFAULT 'none',
            schedule_day INTEGER DEFAULT 1,
            schedule_hour INTEGER DEFAULT 8,
            enabled INTEGER DEFAULT 0,
            last_sent TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Migration: add schedule_tz to custom_reports if missing
    try:
        cursor.execute("SELECT schedule_tz FROM custom_reports LIMIT 1")
    except Exception:
        try:
            cursor.execute("ALTER TABLE custom_reports ADD COLUMN schedule_tz TEXT DEFAULT 'UTC'")
            print("[DB] Migrated custom_reports: added schedule_tz column")
        except Exception:
            pass

    # Migration: add schedule_minute to custom_reports if missing
    try:
        cursor.execute("SELECT schedule_minute FROM custom_reports LIMIT 1")
    except Exception:
        try:
            cursor.execute("ALTER TABLE custom_reports ADD COLUMN schedule_minute INTEGER DEFAULT 0")
            print("[DB] Migrated custom_reports: added schedule_minute column")
        except Exception:
            pass

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS resource_configs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subscription_id TEXT,
            resource_group TEXT,
            resource_type TEXT,
            resource_name TEXT,
            location TEXT,
            sku_name TEXT,
            config_json TEXT,
            power_state TEXT DEFAULT '',
            last_synced TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(subscription_id, resource_group, resource_name)
        )
    """)

    # Migration: add power_state to existing resource_configs if missing
    try:
        cursor.execute("SELECT power_state FROM resource_configs LIMIT 1")
    except Exception:
        cursor.execute("ALTER TABLE resource_configs ADD COLUMN power_state TEXT DEFAULT ''")
        print("[DB] Migrated resource_configs: added power_state column")

    cursor.execute("INSERT OR IGNORE INTO email_settings (id) VALUES (1)")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS integration_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            jira_url TEXT DEFAULT '',
            jira_email TEXT DEFAULT '',
            jira_token TEXT DEFAULT '',
            jira_project TEXT DEFAULT '',
            jira_issue_type TEXT DEFAULT 'Task',
            jira_enabled INTEGER DEFAULT 0,
            jira_admin_token TEXT DEFAULT '',
            jira_mode TEXT DEFAULT 'cloud',
            jira_server_user TEXT DEFAULT '',
            jira_server_password TEXT DEFAULT '',
            bitbucket_workspace TEXT DEFAULT '',
            bitbucket_repo TEXT DEFAULT '',
            bitbucket_token TEXT DEFAULT '',
            bitbucket_enabled INTEGER DEFAULT 0,
            cursor_api_key TEXT DEFAULT '',
            cursor_enabled INTEGER DEFAULT 0,
            openai_api_key TEXT DEFAULT '',
            openai_org_id TEXT DEFAULT '',
            openai_enabled INTEGER DEFAULT 0,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("INSERT OR IGNORE INTO integration_settings (id) VALUES (1)")

    for _col, _ddl in [
        ("jira_admin_token",    "ALTER TABLE integration_settings ADD COLUMN jira_admin_token TEXT DEFAULT ''"),
        ("jira_admin_org_id",   "ALTER TABLE integration_settings ADD COLUMN jira_admin_org_id TEXT DEFAULT ''"),
        ("jira_mode",           "ALTER TABLE integration_settings ADD COLUMN jira_mode TEXT DEFAULT 'cloud'"),
        ("jira_server_user",    "ALTER TABLE integration_settings ADD COLUMN jira_server_user TEXT DEFAULT ''"),
        ("jira_server_password","ALTER TABLE integration_settings ADD COLUMN jira_server_password TEXT DEFAULT ''"),
        # SaaS integrations with a manual / flat monthly cost
        ("cursor_monthly_cost", "ALTER TABLE integration_settings ADD COLUMN cursor_monthly_cost REAL DEFAULT 0"),
        ("twilio_api_key",      "ALTER TABLE integration_settings ADD COLUMN twilio_api_key TEXT DEFAULT ''"),
        ("twilio_enabled",      "ALTER TABLE integration_settings ADD COLUMN twilio_enabled INTEGER DEFAULT 0"),
        ("twilio_monthly_cost", "ALTER TABLE integration_settings ADD COLUMN twilio_monthly_cost REAL DEFAULT 0"),
        ("sendgrid_api_key",    "ALTER TABLE integration_settings ADD COLUMN sendgrid_api_key TEXT DEFAULT ''"),
        ("sendgrid_enabled",    "ALTER TABLE integration_settings ADD COLUMN sendgrid_enabled INTEGER DEFAULT 0"),
        ("sendgrid_monthly_cost","ALTER TABLE integration_settings ADD COLUMN sendgrid_monthly_cost REAL DEFAULT 0"),
    ]:
        try:
            cursor.execute(f"SELECT {_col} FROM integration_settings LIMIT 1")
        except Exception:
            cursor.execute(_ddl)

    def _table_exists(tbl):
        r = cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone()
        return r is not None

    # ── Make integration_settings per-tenant ────────────────────────────────
    # The original table used a single global row (id=1, CHECK(id=1)).
    # Recreate it with a tenant_id column so each tenant has its own
    # Jira/OpenAI/Bitbucket/Cursor configuration.
    cursor.execute("PRAGMA table_info(integration_settings)")
    _is_cols = [r[1] for r in cursor.fetchall()]
    if "tenant_id" not in _is_cols:
        cursor.execute("ALTER TABLE integration_settings RENAME TO integration_settings_old")
        cursor.execute("""
            CREATE TABLE integration_settings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id INTEGER UNIQUE NOT NULL DEFAULT 1,
                jira_url TEXT DEFAULT '',
                jira_email TEXT DEFAULT '',
                jira_token TEXT DEFAULT '',
                jira_project TEXT DEFAULT '',
                jira_issue_type TEXT DEFAULT 'Task',
                jira_enabled INTEGER DEFAULT 0,
                jira_admin_token TEXT DEFAULT '',
                jira_mode TEXT DEFAULT 'cloud',
                jira_server_user TEXT DEFAULT '',
                jira_server_password TEXT DEFAULT '',
                bitbucket_workspace TEXT DEFAULT '',
                bitbucket_repo TEXT DEFAULT '',
                bitbucket_token TEXT DEFAULT '',
                bitbucket_enabled INTEGER DEFAULT 0,
                cursor_api_key TEXT DEFAULT '',
                cursor_enabled INTEGER DEFAULT 0,
                openai_api_key TEXT DEFAULT '',
                openai_org_id TEXT DEFAULT '',
                openai_enabled INTEGER DEFAULT 0,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            INSERT INTO integration_settings (
                tenant_id, jira_url, jira_email, jira_token, jira_project, jira_issue_type,
                jira_enabled, jira_admin_token, jira_mode, jira_server_user, jira_server_password,
                bitbucket_workspace, bitbucket_repo, bitbucket_token, bitbucket_enabled,
                cursor_api_key, cursor_enabled, openai_api_key, openai_org_id, openai_enabled, updated_at
            )
            SELECT 1, jira_url, jira_email, jira_token, jira_project, jira_issue_type,
                   jira_enabled, jira_admin_token, jira_mode, jira_server_user, jira_server_password,
                   bitbucket_workspace, bitbucket_repo, bitbucket_token, bitbucket_enabled,
                   cursor_api_key, cursor_enabled, openai_api_key, openai_org_id, openai_enabled, updated_at
            FROM integration_settings_old
        """)
        cursor.execute("DROP TABLE integration_settings_old")

    # ── Make email_settings per-tenant ──────────────────────────────────────
    # The original table used a single global row (id=1, CHECK(id=1)).
    # Recreate it with a tenant_id column so each tenant has its own
    # SMTP configuration, recipients, and report preferences.
    cursor.execute("PRAGMA table_info(email_settings)")
    _es_cols = [r[1] for r in cursor.fetchall()]
    if "tenant_id" not in _es_cols:
        cursor.execute("ALTER TABLE email_settings RENAME TO email_settings_old")
        cursor.execute("""
            CREATE TABLE email_settings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id INTEGER UNIQUE NOT NULL DEFAULT 1,
                smtp_host TEXT DEFAULT '',
                smtp_port INTEGER DEFAULT 587,
                smtp_user TEXT DEFAULT '',
                smtp_password TEXT DEFAULT '',
                smtp_from TEXT DEFAULT '',
                smtp_use_tls INTEGER DEFAULT 1,
                recipients TEXT DEFAULT '',
                schedule TEXT DEFAULT 'weekly',
                schedule_day INTEGER DEFAULT 1,
                schedule_hour INTEGER DEFAULT 8,
                report_date_range TEXT DEFAULT 'this_month',
                report_date_from TEXT DEFAULT '',
                report_date_to TEXT DEFAULT '',
                report_cloud_provider TEXT DEFAULT '',
                report_sections TEXT DEFAULT '["summary","subscriptions","top_services","top_rgs","trend"]',
                enabled INTEGER DEFAULT 0,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            INSERT INTO email_settings (
                tenant_id, smtp_host, smtp_port, smtp_user, smtp_password, smtp_from, smtp_use_tls,
                recipients, schedule, schedule_day, schedule_hour, report_date_range, report_date_from,
                report_date_to, report_cloud_provider, report_sections, enabled, updated_at
            )
            SELECT 1, smtp_host, smtp_port, smtp_user, smtp_password, smtp_from, smtp_use_tls,
                   recipients, schedule, schedule_day, schedule_hour, report_date_range, report_date_from,
                   report_date_to, report_cloud_provider, report_sections, enabled, updated_at
            FROM email_settings_old
        """)
        cursor.execute("DROP TABLE email_settings_old")

    # ── Migration: tenant_id on custom_reports and email_log ────────────────
    if _table_exists("custom_reports"):
        try:
            cursor.execute("SELECT tenant_id FROM custom_reports LIMIT 1")
        except Exception:
            cursor.execute("ALTER TABLE custom_reports ADD COLUMN tenant_id INTEGER DEFAULT 1")
            print("[DB] Migrated custom_reports: added tenant_id column")

    if _table_exists("email_log"):
        try:
            cursor.execute("SELECT tenant_id FROM email_log LIMIT 1")
        except Exception:
            cursor.execute("ALTER TABLE email_log ADD COLUMN tenant_id INTEGER DEFAULT 1")
            print("[DB] Migrated email_log: added tenant_id column")

    # ── SaaS: tenants ────────────────────────────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS tenants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            plan TEXT DEFAULT 'free' CHECK(plan IN ('free','starter','pro','enterprise')),
            status TEXT DEFAULT 'active' CHECK(status IN ('active','suspended','cancelled')),
            max_users INTEGER DEFAULT 3,
            max_cloud_providers INTEGER DEFAULT 2,
            owner_email TEXT DEFAULT '',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ── SaaS: users ──────────────────────────────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id INTEGER NOT NULL REFERENCES tenants(id),
            email TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            full_name TEXT DEFAULT '',
            role TEXT DEFAULT 'viewer' CHECK(role IN ('admin','editor','viewer')),
            invite_token TEXT,
            invite_accepted INTEGER DEFAULT 0,
            last_login TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(tenant_id, email)
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_tenant ON users(tenant_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_email  ON users(email)")

    # ── Migration: tenant_id on cost_data ────────────────────────────────────
    if _table_exists("cost_data"):
        try:
            cursor.execute("SELECT tenant_id FROM cost_data LIMIT 1")
        except Exception:
            cursor.execute("ALTER TABLE cost_data ADD COLUMN tenant_id INTEGER DEFAULT 1")
            print("[DB] Migrated cost_data: added tenant_id column")

    # ── Migration: tenant_id on cloud_providers ──────────────────────────────
    if _table_exists("cloud_providers"):
        try:
            cursor.execute("SELECT tenant_id FROM cloud_providers LIMIT 1")
        except Exception:
            cursor.execute("ALTER TABLE cloud_providers ADD COLUMN tenant_id INTEGER DEFAULT 1")
            cursor.execute("DROP INDEX IF EXISTS idx_cp_type_id")
            print("[DB] Migrated cloud_providers: added tenant_id column")

    # ── Migration: AWS CloudFormation connect columns on cloud_providers ──────
    if _table_exists("cloud_providers"):
        for col, ddl in [
            ("external_id",      "ALTER TABLE cloud_providers ADD COLUMN external_id TEXT DEFAULT ''"),
            ("handshake_status", "ALTER TABLE cloud_providers ADD COLUMN handshake_status TEXT DEFAULT ''"),
            ("role_arn",         "ALTER TABLE cloud_providers ADD COLUMN role_arn TEXT DEFAULT ''"),
            ("cur_bucket",       "ALTER TABLE cloud_providers ADD COLUMN cur_bucket TEXT DEFAULT ''"),
            ("cur_report_name",  "ALTER TABLE cloud_providers ADD COLUMN cur_report_name TEXT DEFAULT ''"),
            ("cur_report_prefix","ALTER TABLE cloud_providers ADD COLUMN cur_report_prefix TEXT DEFAULT ''"),
        ]:
            try:
                cursor.execute(f"SELECT {col} FROM cloud_providers LIMIT 1")
            except Exception:
                try:
                    cursor.execute(ddl)
                    print(f"[DB] cloud_providers: added {col} column")
                except Exception as e2:
                    print(f"[DB] cloud_providers migration skipped {col}: {e2}")

    # ── Migration: allow 'atlassian' provider_type on cloud_providers ─────────
    # The original CHECK only permitted aws/gcp/azure. Atlassian (Jira/Confluence)
    # is a cost provider too, so relax the CHECK. Schema-agnostic rebuild: reads
    # the live column list so it stays faithful regardless of prior ALTERs.
    if _table_exists("cloud_providers"):
        try:
            row = cursor.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='cloud_providers'"
            ).fetchone()
            create_sql = row[0] if row else ""
            if create_sql and "'atlassian'" not in create_sql and "CHECK(provider_type" in create_sql:
                new_sql = create_sql.replace(
                    "'aws','gcp','azure'", "'aws','gcp','azure','atlassian','openai'"
                ).replace("CREATE TABLE cloud_providers", "CREATE TABLE cloud_providers_new", 1)
                cols = [r[1] for r in cursor.execute("PRAGMA table_info(cloud_providers)")]
                collist = ",".join(cols)
                cursor.execute("PRAGMA foreign_keys=OFF")
                cursor.execute(new_sql)
                cursor.execute(
                    f"INSERT INTO cloud_providers_new ({collist}) SELECT {collist} FROM cloud_providers"
                )
                cursor.execute("DROP TABLE cloud_providers")
                cursor.execute("ALTER TABLE cloud_providers_new RENAME TO cloud_providers")
                cursor.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_cp_type_id "
                    "ON cloud_providers(provider_type, provider_id)"
                )
                cursor.execute("PRAGMA foreign_keys=ON")
                print("[DB] cloud_providers: relaxed CHECK to allow 'atlassian'")
        except Exception as e2:
            print(f"[DB] cloud_providers atlassian CHECK migration skipped: {e2}")

    # ── Atlassian per-user price cache (refreshed out-of-band by the scraper) ──
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS atlassian_pricing (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_name   TEXT NOT NULL,
            plan           TEXT NOT NULL,
            price_per_user REAL NOT NULL DEFAULT 0.0,
            currency       TEXT DEFAULT 'USD',
            users_basis    INTEGER DEFAULT 0,
            source         TEXT DEFAULT 'seed',
            scraped_at     TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_atlassian_pricing ON atlassian_pricing(product_name, plan)"
    )
    # ── Atlassian users (per-org user directory captured at each cost sync) ────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS atlassian_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id         INTEGER,
            org_id            TEXT NOT NULL,
            account_id        TEXT NOT NULL,
            name              TEXT,
            email             TEXT,
            status            TEXT,   -- active / inactive / for_deletion / suspended
            membership_status TEXT,
            last_active       TEXT,   -- most recent activity date across products
            products          TEXT,   -- JSON list of product keys
            synced_at         TEXT,
            UNIQUE(tenant_id, org_id, account_id)
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_atlassian_users ON atlassian_users(tenant_id, org_id)"
    )
    # ── Cursor team members (per-user spend captured at each cost sync) ────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS cursor_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id             INTEGER,
            user_id               TEXT,
            name                  TEXT,
            email                 TEXT,
            role                  TEXT,
            spend_cents           REAL DEFAULT 0,
            included_cents        REAL DEFAULT 0,
            fast_premium_requests INTEGER DEFAULT 0,
            synced_at             TEXT,
            UNIQUE(tenant_id, user_id)
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cursor_users ON cursor_users(tenant_id)")
    # ── Cursor usage events aggregated per (user, model) ──────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS cursor_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id       INTEGER,
            email           TEXT,
            model           TEXT,
            included_cents  REAL DEFAULT 0,
            on_demand_cents REAL DEFAULT 0,
            tokens          INTEGER DEFAULT 0,
            events          INTEGER DEFAULT 0,
            synced_at       TEXT,
            UNIQUE(tenant_id, email, model)
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cursor_usage ON cursor_usage(tenant_id)")
    # Migration: per-account tag on cursor tables (multi-team Cursor support).
    for _tbl in ("cursor_users", "cursor_usage"):
        try:
            cursor.execute(f"SELECT account FROM {_tbl} LIMIT 1")
        except Exception:
            try:
                cursor.execute(f"ALTER TABLE {_tbl} ADD COLUMN account TEXT DEFAULT ''")
            except Exception:
                pass
    # Migration: store multiple Cursor accounts (name + key) as JSON.
    try:
        cursor.execute("SELECT cursor_accounts FROM integration_settings LIMIT 1")
    except Exception:
        try:
            cursor.execute("ALTER TABLE integration_settings ADD COLUMN cursor_accounts TEXT DEFAULT ''")
        except Exception:
            pass
    # Migration: ChatGPT (seat-based) subscription on the same OpenAI account —
    # billed separately from API usage and not available via the API, so it's a
    # manual monthly amount mirrored into cost_data under cloud_provider='openai'.
    for _col, _decl in (("openai_chatgpt_monthly", "REAL DEFAULT 0"),
                        ("openai_chatgpt_seats", "INTEGER DEFAULT 0"),
                        ("openai_chatgpt_members", "TEXT DEFAULT ''"),
                        ("openai_chatgpt_teams", "TEXT DEFAULT ''")):
        try:
            cursor.execute(f"SELECT {_col} FROM integration_settings LIMIT 1")
        except Exception:
            try:
                cursor.execute(f"ALTER TABLE integration_settings ADD COLUMN {_col} {_decl}")
            except Exception:
                pass
    # Migration: multiple OpenAI accounts (name + key + org) as JSON.
    try:
        cursor.execute("SELECT openai_accounts FROM integration_settings LIMIT 1")
    except Exception:
        try:
            cursor.execute("ALTER TABLE integration_settings ADD COLUMN openai_accounts TEXT DEFAULT ''")
        except Exception:
            pass
    # Migration: custom-range budgets (period='custom' uses these explicit dates).
    for _col in ("start_date", "end_date"):
        try:
            cursor.execute(f"SELECT {_col} FROM budgets LIMIT 1")
        except Exception:
            try:
                cursor.execute(f"ALTER TABLE budgets ADD COLUMN {_col} TEXT DEFAULT ''")
            except Exception:
                pass
    # Seed baseline Atlassian list prices once (the standalone scraper refreshes
    # these later). jira-software/standard is a real scraped value; rest are list.
    if cursor.execute("SELECT COUNT(*) FROM atlassian_pricing").fetchone()[0] == 0:
        cursor.executemany(
            "INSERT INTO atlassian_pricing(product_name,plan,price_per_user,currency,source) VALUES(?,?,?,?,?)",
            [
                ("jira-software", "standard", 9.05, "USD", "seed"),
                ("jira-software", "premium", 15.25, "USD", "seed"),
                ("confluence", "standard", 6.05, "USD", "seed"),
                ("confluence", "premium", 11.55, "USD", "seed"),
                ("jira-service-management", "standard", 22.05, "USD", "seed"),
                ("jira-service-management", "premium", 49.35, "USD", "seed"),
                ("jira-core", "standard", 5.16, "USD", "seed"),
                ("jira-core", "premium", 10.05, "USD", "seed"),
                ("jira-work-management", "standard", 5.16, "USD", "seed"),
                ("jira-work-management", "premium", 10.05, "USD", "seed"),
            ],
        )

    # ── Migration: per-tenant auto-sync interval ─────────────────────────────
    if _table_exists("tenants"):
        try:
            cursor.execute("SELECT auto_sync_interval_hours FROM tenants LIMIT 1")
        except Exception:
            try:
                cursor.execute("ALTER TABLE tenants ADD COLUMN auto_sync_interval_hours INTEGER DEFAULT 6")
                print("[DB] tenants: added auto_sync_interval_hours column")
            except Exception as e2:
                print(f"[DB] tenants migration skipped auto_sync_interval_hours: {e2}")

    # ── Migration: tenant_id on budgets ──────────────────────────────────────
    if _table_exists("budgets"):
        try:
            cursor.execute("SELECT tenant_id FROM budgets LIMIT 1")
        except Exception:
            cursor.execute("ALTER TABLE budgets ADD COLUMN tenant_id INTEGER DEFAULT 1")
            print("[DB] Migrated budgets: added tenant_id column")

    # ── Migration: tenant_id on subscriptions ────────────────────────────────
    if _table_exists("subscriptions"):
        try:
            cursor.execute("SELECT tenant_id FROM subscriptions LIMIT 1")
        except Exception:
            cursor.execute("ALTER TABLE subscriptions ADD COLUMN tenant_id INTEGER DEFAULT 1")
            print("[DB] Migrated subscriptions: added tenant_id column")

    # ── Migration: tenant_id on activity_logs ────────────────────────────────
    if _table_exists("activity_logs"):
        try:
            cursor.execute("SELECT tenant_id FROM activity_logs LIMIT 1")
        except Exception:
            cursor.execute("ALTER TABLE activity_logs ADD COLUMN tenant_id INTEGER DEFAULT 1")
            print("[DB] Migrated activity_logs: added tenant_id column")

    # ── Migration: tenant_id on saved_filters ────────────────────────────────
    if _table_exists("saved_filters"):
        try:
            cursor.execute("SELECT tenant_id FROM saved_filters LIMIT 1")
        except Exception:
            cursor.execute("ALTER TABLE saved_filters ADD COLUMN tenant_id INTEGER DEFAULT 1")
            print("[DB] Migrated saved_filters: added tenant_id column")

    # ── Seed: default tenant for existing single-tenant data ─────────────────
    cursor.execute("""
        INSERT OR IGNORE INTO tenants (id, slug, name, plan, owner_email)
        VALUES (1, 'default', 'Default Organization', 'pro', 'admin@localhost')
    """)

    # ── Multi-cloud: cloud_providers ─────────────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS cloud_providers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            provider_type TEXT NOT NULL CHECK(provider_type IN ('aws','gcp','azure','atlassian','openai')),
            name TEXT NOT NULL,
            provider_id TEXT NOT NULL,
            credentials_json TEXT NOT NULL DEFAULT '{}',
            enabled INTEGER DEFAULT 1,
            last_sync TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_cp_type_id ON cloud_providers(provider_type, provider_id)")

    # ── Budget alerts ────────────────────────────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS budgets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            provider_type TEXT DEFAULT 'all',
            provider_id TEXT DEFAULT '',
            amount REAL NOT NULL,
            period TEXT DEFAULT 'monthly',
            alert_thresholds TEXT DEFAULT '[80,100]',
            alert_channels TEXT DEFAULT '["email"]',
            enabled INTEGER DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS budget_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            budget_id INTEGER NOT NULL REFERENCES budgets(id),
            threshold_pct INTEGER NOT NULL,
            current_spend REAL NOT NULL,
            budget_amount REAL NOT NULL,
            notified_via TEXT DEFAULT '[]',
            triggered_at TEXT DEFAULT CURRENT_TIMESTAMP,
            resolved_at TEXT
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_ba_budget ON budget_alerts(budget_id)")

    # ── Migration: cloud_provider column on cost_data ────────────────────────
    try:
        cursor.execute("SELECT cloud_provider FROM cost_data LIMIT 1")
    except Exception:
        cursor.execute("ALTER TABLE cost_data ADD COLUMN cloud_provider TEXT DEFAULT 'azure'")
        cursor.execute("UPDATE cost_data SET cloud_provider='azure' WHERE cloud_provider IS NULL")
        print("[DB] Migrated cost_data: added cloud_provider column")

    # ── Indexes for cost_data (safe to re-run — IF NOT EXISTS) ──────────────
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cost_date       ON cost_data(date)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cost_cloud      ON cost_data(cloud_provider)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cost_sub        ON cost_data(subscription_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cost_cloud_date ON cost_data(cloud_provider, date)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cost_sub_date   ON cost_data(subscription_id, date)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cost_rg         ON cost_data(resource_group)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cost_service    ON cost_data(service_name)")
    print("[DB] cost_data indexes ensured.")

    # ── Normalize cost_data.date to plain YYYY-MM-DD ────────────────────────
    # Different sync paths historically stored dates as either '2026-06-10' or
    # '2026-06-10T00:00:00Z', which split the same day into two rows in every
    # GROUP BY date query (client reports, trends, budgets). cost_data is daily
    # granularity, so the time portion is always midnight — safe to strip.
    try:
        _norm = cursor.execute(
            "UPDATE cost_data SET date = substr(date,1,10) WHERE length(date) > 10"
        ).rowcount
        if _norm:
            print(f"[DB] cost_data: normalized {_norm} timestamped date(s) to YYYY-MM-DD")
        # Safety net: auto-normalize any future insert from ANY write path
        # (database.py, app.py, cur_importer.py, …). The WHEN guard means clean
        # rows skip the trigger body entirely, so bulk syncs pay ~no overhead.
        cursor.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_cost_data_normalize_date
            AFTER INSERT ON cost_data
            FOR EACH ROW WHEN length(NEW.date) > 10
            BEGIN
                UPDATE cost_data SET date = substr(NEW.date,1,10) WHERE id = NEW.id;
            END
        """)
        print("[DB] cost_data: date-normalization trigger ensured.")
    except Exception as _e:
        print(f"[DB] cost_data date normalization skipped: {_e}")

    # ── Remove old CHECK constraint on budgets.period (blocks daily/weekly) ──
    try:
        row = cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='budgets'").fetchone()
        if row and "CHECK" in (row[0] or ""):
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS budgets_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    provider_type TEXT DEFAULT 'all',
                    provider_id TEXT DEFAULT '',
                    amount REAL NOT NULL,
                    period TEXT DEFAULT 'monthly',
                    alert_thresholds TEXT DEFAULT '[80,100]',
                    alert_channels TEXT DEFAULT '["email"]',
                    enabled INTEGER DEFAULT 1,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    resource_group TEXT DEFAULT '',
                    service_name TEXT DEFAULT '',
                    scope_label TEXT DEFAULT '',
                    tenant_id INTEGER DEFAULT 1
                )
            """)
            cursor.execute("""
                INSERT INTO budgets_new
                    (id,name,provider_type,provider_id,amount,period,
                     alert_thresholds,alert_channels,enabled,created_at,updated_at,tenant_id)
                SELECT id,name,provider_type,provider_id,amount,period,
                       alert_thresholds,alert_channels,enabled,created_at,updated_at,
                       COALESCE(tenant_id,1)
                FROM budgets
            """)
            cursor.execute("DROP TABLE budgets")
            cursor.execute("ALTER TABLE budgets_new RENAME TO budgets")
            print("[DB] budgets: removed CHECK constraint, added daily/weekly period support")
    except Exception as e:
        print(f"[DB] budgets migration: {e}")

    # ── Budget granular filters migration ────────────────────────────────────
    for col, ddl in [
        ("resource_group", "ALTER TABLE budgets ADD COLUMN resource_group TEXT DEFAULT ''"),
        ("service_name",   "ALTER TABLE budgets ADD COLUMN service_name TEXT DEFAULT ''"),
        ("scope_label",    "ALTER TABLE budgets ADD COLUMN scope_label TEXT DEFAULT ''"),
        ("alert_emails",   "ALTER TABLE budgets ADD COLUMN alert_emails TEXT DEFAULT ''"),
    ]:
        try:
            cursor.execute(f"SELECT {col} FROM budgets LIMIT 1")
        except Exception:
            try:
                cursor.execute(ddl)
                print(f"[DB] budgets: added {col} column")
            except Exception as e2:
                print(f"[DB] budgets migration skipped {col}: {e2}")

    # ── Clean up zombie "running" sync_log entries left by killed/restarted workers
    cursor.execute("""
        UPDATE sync_log SET status='abandoned', sync_end=CURRENT_TIMESTAMP,
               error_message='Process killed or restarted before completion'
        WHERE status='running'
    """)

    # ── AWS one-click setup tokens ───────────────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS aws_setup_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token TEXT UNIQUE NOT NULL,
            tenant_id INTEGER NOT NULL,
            status TEXT DEFAULT 'pending',
            provider_id TEXT DEFAULT '',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            expires_at TEXT NOT NULL,
            used INTEGER DEFAULT 0
        )
    """)

    # ── Azure one-click setup tokens ─────────────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS azure_setup_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token TEXT UNIQUE NOT NULL,
            tenant_id INTEGER NOT NULL,
            status TEXT DEFAULT 'pending',
            provider_id TEXT DEFAULT '',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            expires_at TEXT NOT NULL,
            used INTEGER DEFAULT 0
        )
    """)

    # ── GCP one-click setup tokens ───────────────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS gcp_setup_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token TEXT UNIQUE NOT NULL,
            tenant_id INTEGER NOT NULL,
            status TEXT DEFAULT 'pending',
            provider_id TEXT DEFAULT '',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            expires_at TEXT NOT NULL,
            used INTEGER DEFAULT 0
        )
    """)

    # ── Client tagging & cost allocation ────────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS clients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id INTEGER NOT NULL DEFAULT 1,
            name TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_clients_tenant ON clients(tenant_id)")

    # Migration: add report-scheduling columns to clients if missing
    for col, ddl in [
        ("recipients",    "ALTER TABLE clients ADD COLUMN recipients TEXT DEFAULT ''"),
        ("schedule",      "ALTER TABLE clients ADD COLUMN schedule TEXT DEFAULT 'none'"),
        ("schedule_day",  "ALTER TABLE clients ADD COLUMN schedule_day INTEGER DEFAULT 1"),
        ("schedule_hour", "ALTER TABLE clients ADD COLUMN schedule_hour INTEGER DEFAULT 8"),
        ("schedule_minute","ALTER TABLE clients ADD COLUMN schedule_minute INTEGER DEFAULT 0"),
        ("schedule_tz",   "ALTER TABLE clients ADD COLUMN schedule_tz TEXT DEFAULT 'UTC'"),
        ("last_sent",     "ALTER TABLE clients ADD COLUMN last_sent TEXT"),
    ]:
        try:
            cursor.execute(f"SELECT {col} FROM clients LIMIT 1")
        except Exception:
            cursor.execute(ddl)
            print(f"[DB] Migrated clients: added {col} column")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS client_report_schedules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
            tenant_id INTEGER NOT NULL DEFAULT 1,
            name TEXT NOT NULL DEFAULT '',
            recipients TEXT NOT NULL DEFAULT '',
            schedule TEXT NOT NULL DEFAULT 'none',
            schedule_day INTEGER DEFAULT 1,
            schedule_hour INTEGER DEFAULT 8,
            schedule_minute INTEGER DEFAULT 0,
            schedule_tz TEXT DEFAULT 'UTC',
            data_lag_days INTEGER DEFAULT 0,
            enabled INTEGER DEFAULT 1,
            last_sent TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_client_report_schedules_client ON client_report_schedules(client_id)")

    # Migration: add data_lag_days to client_report_schedules if missing (existing DBs)
    try:
        cursor.execute("SELECT data_lag_days FROM client_report_schedules LIMIT 1")
    except Exception:
        cursor.execute("ALTER TABLE client_report_schedules ADD COLUMN data_lag_days INTEGER DEFAULT 0")
        print("[DB] Migrated client_report_schedules: added data_lag_days column")

    # One-time migration: carry each client's single legacy schedule (columns on
    # clients: recipients/schedule/schedule_day/hour/minute/tz/last_sent) into its
    # own row here, so existing schedules keep firing under the new multi-schedule
    # model instead of silently vanishing. Only runs if the new table is empty.
    try:
        _existing = cursor.execute("SELECT COUNT(*) FROM client_report_schedules").fetchone()[0]
        if _existing == 0:
            _legacy = cursor.execute(
                "SELECT id, tenant_id, recipients, schedule, schedule_day, schedule_hour, "
                "schedule_minute, schedule_tz, last_sent FROM clients "
                "WHERE schedule IS NOT NULL AND schedule != 'none' AND COALESCE(recipients,'') != ''"
            ).fetchall()
            for r in _legacy:
                cursor.execute(
                    "INSERT INTO client_report_schedules (client_id, tenant_id, name, recipients, schedule, "
                    "schedule_day, schedule_hour, schedule_minute, schedule_tz, enabled, last_sent) "
                    "VALUES (?, ?, 'Default', ?, ?, ?, ?, ?, ?, 1, ?)",
                    (r["id"], r["tenant_id"], r["recipients"], r["schedule"], r["schedule_day"],
                     r["schedule_hour"], r["schedule_minute"], r["schedule_tz"], r["last_sent"])
                )
            if _legacy:
                print(f"[DB] Migrated {len(_legacy)} legacy client schedule(s) into client_report_schedules")
    except Exception as _mig_err:
        print(f"[DB] client_report_schedules migration skipped: {_mig_err}")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS client_mappings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
            cloud TEXT NOT NULL DEFAULT 'azure',
            filter_type TEXT NOT NULL,
            value TEXT NOT NULL
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cm_client ON client_mappings(client_id)")

    # Migration: recreate client_mappings without CHECK constraint if it still has one
    try:
        sql = cursor.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='client_mappings'"
        ).fetchone()
        if sql and "CHECK" in (sql[0] or ""):
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS client_mappings_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
                    cloud TEXT NOT NULL DEFAULT 'azure',
                    filter_type TEXT NOT NULL,
                    value TEXT NOT NULL
                )
            """)
            cursor.execute("INSERT INTO client_mappings_new SELECT * FROM client_mappings")
            cursor.execute("DROP TABLE client_mappings")
            cursor.execute("ALTER TABLE client_mappings_new RENAME TO client_mappings")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_cm_client ON client_mappings(client_id)")
            print("[DB] client_mappings: removed CHECK constraint to support service_name filter_type")
    except Exception as e:
        print(f"[DB] client_mappings migration: {e}")

    # ── Manually-added costs (tools/subscriptions not visible to cloud APIs) ─
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS manual_costs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id INTEGER NOT NULL DEFAULT 1,
            client_id INTEGER REFERENCES clients(id) ON DELETE CASCADE,
            item_name TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'Other',
            amount REAL NOT NULL DEFAULT 0,
            currency TEXT NOT NULL DEFAULT 'USD',
            cost_month TEXT NOT NULL,
            recurring INTEGER NOT NULL DEFAULT 0,
            notes TEXT DEFAULT '',
            team TEXT DEFAULT '',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_manual_costs_tenant ON manual_costs(tenant_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_manual_costs_client ON manual_costs(client_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_manual_costs_month ON manual_costs(cost_month)")
    # Migration: add team tag to existing manual_costs tables.
    try:
        cursor.execute("SELECT team FROM manual_costs LIMIT 1")
    except Exception:
        try:
            cursor.execute("ALTER TABLE manual_costs ADD COLUMN team TEXT DEFAULT ''")
        except Exception:
            pass

    # Migration: per-client report section selection (JSON list of enabled sections).
    try:
        cursor.execute("SELECT report_sections FROM clients LIMIT 1")
    except Exception:
        try:
            cursor.execute("ALTER TABLE clients ADD COLUMN report_sections TEXT DEFAULT ''")
        except Exception:
            pass

    conn.commit()
    conn.close()
    print("[DB] Database initialized successfully.")


def upsert_subscriptions(subs):
    """Insert or update subscriptions from Azure discovery."""
    conn = get_db()
    for s in subs:
        conn.execute("""
            INSERT INTO subscriptions (subscription_id, name, state)
            VALUES (?, ?, ?)
            ON CONFLICT(subscription_id) DO UPDATE SET name=excluded.name, state=excluded.state
        """, (s["subscription_id"], s["name"], s["state"]))
    conn.commit()
    conn.close()


def get_subscriptions(enabled_only=False, tenant_id=None):
    conn = get_db()
    params = []
    conditions = []
    if enabled_only:
        conditions.append("enabled = 1")
    if tenant_id is not None:
        conditions.append("tenant_id = ?")
        params.append(tenant_id)
    query = "SELECT * FROM subscriptions"
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY name"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def toggle_subscription(subscription_id, enabled, tenant_id=None):
    conn = get_db()
    if tenant_id is not None:
        cur = conn.execute("UPDATE subscriptions SET enabled = ? WHERE subscription_id = ? AND tenant_id = ?",
                           (1 if enabled else 0, subscription_id, tenant_id))
    else:
        cur = conn.execute("UPDATE subscriptions SET enabled = ? WHERE subscription_id = ?", (1 if enabled else 0, subscription_id))
    conn.commit()
    affected = cur.rowcount
    conn.close()
    return affected


def update_subscription_sync_time(subscription_id, sync_type="cost"):
    conn = get_db()
    col = "last_cost_sync" if sync_type == "cost" else "last_activity_sync"
    conn.execute(f"UPDATE subscriptions SET {col} = ? WHERE subscription_id = ?",
                 (datetime.utcnow().isoformat(), subscription_id))
    conn.commit()
    conn.close()


def insert_cost_records(records, tenant_id=None):
    if not records:
        return 0

    conn = get_db()
    cursor = conn.cursor()
    if tenant_id is not None:
        records = [tuple(r) + (tenant_id,) for r in records]
        cursor.executemany("""
            INSERT INTO cost_data (date, resource_group, service_name, resource_type,
                                   resource_name, meter_category, meter_subcategory,
                                   cost, currency, subscription_id, tags, cloud_provider, tenant_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, records)
    else:
        cursor.executemany("""
            INSERT INTO cost_data (date, resource_group, service_name, resource_type,
                                   resource_name, meter_category, meter_subcategory,
                                   cost, currency, subscription_id, tags, cloud_provider)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, records)
    conn.commit()
    count = cursor.rowcount
    conn.close()
    return count


def clear_cost_data(subscription_id=None):
    conn = get_db()
    if subscription_id:
        conn.execute("DELETE FROM cost_data WHERE subscription_id = ?", (subscription_id,))
    else:
        conn.execute("DELETE FROM cost_data")
    conn.commit()
    conn.close()


def delete_cost_data_by_date(date_from, date_to, subscription_id=None, tenant_id=None):
    conn = get_db()
    cursor = conn.cursor()
    query = "DELETE FROM cost_data WHERE date >= ? AND date <= ?"
    params = [date_from, date_to]
    if subscription_id:
        query += " AND subscription_id = ?"
        params.append(subscription_id)
    if tenant_id is not None:
        query += " AND tenant_id = ?"
        params.append(tenant_id)
    cursor.execute(query, params)
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return deleted


def get_latest_cost_date(subscription_id=None):
    conn = get_db()
    if subscription_id:
        row = conn.execute("SELECT MAX(date) as max_date FROM cost_data WHERE subscription_id = ?",
                           (subscription_id,)).fetchone()
    else:
        row = conn.execute("SELECT MAX(date) as max_date FROM cost_data").fetchone()
    conn.close()
    return row["max_date"] if row and row["max_date"] else None


def log_sync(sync_start, date_from, date_to, tenant_id=None, triggered_by="manual"):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO sync_log (sync_start, date_from, date_to, status, tenant_id, triggered_by)
        VALUES (?, ?, ?, 'running', ?, ?)
    """, (sync_start, date_from, date_to, tenant_id, triggered_by))
    conn.commit()
    sync_id = cursor.lastrowid
    conn.close()
    return sync_id


def update_sync_log(sync_id, status, records_fetched=0, error_message=None):
    conn = get_db()
    conn.execute("""
        UPDATE sync_log SET sync_end=?, status=?, records_fetched=?, error_message=?
        WHERE id=?
    """, (datetime.utcnow().isoformat(), status, records_fetched, error_message, sync_id))
    conn.commit()
    conn.close()


def query_costs(filters=None, tenant_id=None, reporting_currency=None):
    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency)
    # Aggregate SKU-level rows into one row per day/cloud/project/service/resource
    # so the Cost Data table shows one line per logical grouping, not per billing SKU.
    granularity = (filters or {}).get("granularity", "daily")
    date_expr = "substr(date,1,7)" if granularity == "monthly" else "substr(date,1,10)"
    where = "WHERE 1=1"
    params = []

    if filters:
        if filters.get("subscription_ids"):
            sub_ids = filters["subscription_ids"]
            placeholders = ",".join(["?"] * len(sub_ids))
            cond = f"subscription_id IN ({placeholders})"
            params.extend(sub_ids)
            if filters.get("include_blank_subscription"):
                cond = f"({cond} OR subscription_id IS NULL OR subscription_id='')"
            where += f" AND {cond}"
        elif filters.get("include_blank_subscription"):
            where += " AND (subscription_id IS NULL OR subscription_id='')"
        elif filters.get("subscription_id"):
            where += " AND subscription_id = ?"
            params.append(filters["subscription_id"])
        if filters.get("date_from"):
            where += " AND date >= ?"
            params.append(filters["date_from"])
        if filters.get("date_to"):
            where += " AND date <= ?"
            params.append(filters["date_to"])
        if filters.get("resource_groups"):
            vals = filters["resource_groups"]
            placeholders = ",".join(["?"] * len(vals))
            cond = f"resource_group IN ({placeholders})"
            params.extend(vals)
            if filters.get("include_blank_resource_group"):
                cond = f"({cond} OR resource_group IS NULL OR resource_group='')"
            where += f" AND {cond}"
        elif filters.get("include_blank_resource_group"):
            where += " AND (resource_group IS NULL OR resource_group='')"
        elif filters.get("resource_group"):
            where += " AND resource_group LIKE ?"
            params.append(f"%{filters['resource_group']}%")
        if filters.get("service_names"):
            vals = filters["service_names"]
            placeholders = ",".join(["?"] * len(vals))
            cond = f"service_name IN ({placeholders})"
            params.extend(vals)
            if filters.get("include_blank_service"):
                cond = f"({cond} OR service_name IS NULL OR service_name='')"
            where += f" AND {cond}"
        elif filters.get("include_blank_service"):
            where += " AND (service_name IS NULL OR service_name='')"
        elif filters.get("service_name"):
            where += " AND service_name = ?"
            params.append(filters['service_name'])
        if filters.get("resource_names"):
            vals = [v for v in filters["resource_names"] if v != "__RESERVATIONS__"]
            want_resv = "__RESERVATIONS__" in filters["resource_names"]
            conds = []
            if vals:
                placeholders = ",".join(["?"] * len(vals))
                conds.append(f"resource_name IN ({placeholders})")
                params.extend(vals)
            if want_resv:
                conds.append("LOWER(resource_type)='reservationorders'")
            if conds:
                where += " AND (" + " OR ".join(conds) + ")"
        if filters.get("resource_type"):
            where += " AND resource_type LIKE ?"
            params.append(f"%{filters['resource_type']}%")
        if filters.get("meter_categories"):
            vals = filters["meter_categories"]
            placeholders = ",".join(["?"] * len(vals))
            cond = f"meter_category IN ({placeholders})"
            params.extend(vals)
            if filters.get("include_blank_meter_category"):
                cond = f"({cond} OR meter_category IS NULL OR meter_category='')"
            where += f" AND {cond}"
        elif filters.get("include_blank_meter_category"):
            where += " AND (meter_category IS NULL OR meter_category='')"
        if filters.get("meter_category"):
            where += " AND meter_category LIKE ?"
            params.append(f"%{filters['meter_category']}%")
        if filters.get("search"):
            where += """ AND (resource_group LIKE ? OR service_name LIKE ?
                         OR resource_type LIKE ? OR resource_name LIKE ?
                         OR meter_category LIKE ?)"""
            s = f"%{filters['search']}%"
            params.extend([s, s, s, s, s])
        if filters.get("cloud_provider"):
            where += " AND cloud_provider = ?"
            params.append(filters["cloud_provider"])

    if tenant_id is not None:
        where += " AND tenant_id = ?"
        params.append(tenant_id)

    # Support injected client mapping filter (OR-based, built by build_client_sql_filter)
    if filters and filters.get("_extra_where"):
        where += " " + filters["_extra_where"]
        params.extend(filters.get("_extra_params") or [])

    # Roll-up dimension for the Cost Data table. Default = per-resource line items;
    # other modes collapse rows into Resource Group / Service / Account totals.
    group_mode = (filters or {}).get("group_by", "resource")
    dim_map = {
        "resource":       ["cloud_provider", "resource_group", "service_name", "resource_type", "resource_name", "subscription_id", "meter_category"],
        # Same as "resource" plus meter_subcategory (Usage Type) -- kept as its own
        # mode rather than added to "resource" so the main Cost Data table (and
        # other query_costs("resource") callers) don't silently get split into
        # more rows by a dimension they never asked for.
        "resource_detail": ["cloud_provider", "resource_group", "service_name", "resource_type", "resource_name", "subscription_id", "meter_category", "meter_subcategory"],
        "resource_group": ["cloud_provider", "resource_group", "subscription_id"],
        "service":        ["cloud_provider", "service_name", "subscription_id"],
        "account":        ["cloud_provider", "subscription_id"],
    }
    group_dims = dim_map.get(group_mode, dim_map["resource"])
    # When grouping by resource group, label commitment rows (RI/Reservations/
    # Savings Plans/CUDs) instead of leaving them blank.
    def _dim_expr(d):
        if d == "resource_group" and group_mode == "resource_group":
            return _rg_commitment_label_sql()
        return d
    # Always emit the same output columns; non-grouped ones come back NULL.
    out_cols = ["resource_group", "service_name", "resource_type", "resource_name", "subscription_id", "meter_category", "meter_subcategory"]
    select_cols = ",\n            ".join(
        (f"{_dim_expr(c)} AS {c}" if c in group_dims else f"NULL AS {c}") for c in out_cols
    )
    group_by_cols = ", ".join(_dim_expr(d) for d in group_dims)

    # Sorting must happen in SQL, not in the browser. The grid only ever holds
    # one page (100 rows) of a result set that can run to tens of thousands, so
    # a client-side sort just reorders whatever happened to load -- clicking
    # "sort A-Z" on Resource surfaced '1312ab43-...' as first when the real
    # first across 24,233 rows was '$system'.
    _SORTABLE = {
        "date": date_expr,
        "cloud_provider": "cloud_provider",
        # Must be the same expression the GROUP BY uses, which differs by mode.
        "resource_group": _dim_expr("resource_group"),
        "service_name": "service_name",
        "resource_name": _display_resource_sort_expr(),
        "meter_category": "meter_category",
        "subscription_id": "subscription_id",
        "cost": "cost",
    }
    # Which grouped columns each sort expression actually reads. A roll-up mode
    # only groups by its own dimensions, and _nocase_order_expr wraps the term
    # in LOWER() -- an expression, unlike a bare column name, is not matched
    # against the SELECT aliases, so it resolves to the base table column and
    # Postgres demands it be in GROUP BY. Sorting any column the active mode
    # does not group by therefore returned a 500 ("column cost_data.
    # resource_group must appear in the GROUP BY clause"); fall back to the
    # default order instead. resource_name's key mirrors the display transform,
    # which reads three columns, so all three have to be grouped.
    _SORT_DEPS = {
        "date": (),
        "cost": (),
        "cloud_provider": ("cloud_provider",),
        "resource_group": ("resource_group",),
        "service_name": ("service_name",),
        "resource_name": ("resource_name", "resource_type", "service_name"),
        "meter_category": ("meter_category",),
        "subscription_id": ("subscription_id",),
    }
    sort_by = (filters or {}).get("sort_by")
    sort_dir = "ASC" if str((filters or {}).get("sort_dir", "")).lower() == "asc" else "DESC"
    sortable_here = (
        sort_by in _SORTABLE
        and all(d in group_dims for d in _SORT_DEPS.get(sort_by, ()))
    )
    if sort_by == "date":
        # Keep the original default's cost tiebreak within a day.
        order_by = f"{date_expr} {sort_dir}, cost DESC"
    elif sortable_here:
        col = _SORTABLE[sort_by]
        # Text columns sort case-insensitively so "Apple" and "apple" sit
        # together, matching what the user sees in the grid.
        if sort_by != "cost":
            col = _nocase_order_expr(col)
        # Stable, predictable ordering for ties.
        order_by = f"{col} {sort_dir}, {date_expr} DESC, cost DESC"
    else:
        order_by = f"{date_expr} DESC, cost DESC"   # unchanged default

    query = f"""
        SELECT
            {date_expr} AS date,
            cloud_provider,
            {select_cols},
            SUM({_cost})   AS cost,
            COUNT(*)    AS line_count,
            MAX(currency) AS currency,
            MAX(tags)   AS tags,
            tenant_id
        FROM cost_data
        {where}
        GROUP BY {date_expr}, {group_by_cols}, tenant_id
        ORDER BY {order_by}
    """

    if filters and filters.get("limit"):
        query += " LIMIT ?"
        params.append(filters["limit"])
        if filters.get("offset") is not None:
            query += " OFFSET ?"
            params.append(filters["offset"])

    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# Keyword buckets for the Advance Cost report's cost-group chips, one ruleset
# per cloud since AWS/Azure/GCP use completely different service-name
# vocabularies. AWS side is matched against cur_importer.py's service_name
# remapping (Amazon EC2, EBS Storage, NAT Gateway, RDS Instances, etc.);
# Azure/GCP sides against the raw service names in cost_data. Best-effort
# classification, not stored data — none of the sources carry a cost-group
# field. GCP's real-world mix skews heavily toward AI/ML API line items
# (Gemini, Translate, Vertex AI, etc.), not classic infra — verified against
# live tenant data before writing these rules, not guessed.
_ADV_COST_GROUP_RULES = {
    "aws": [
        ("Storage", ("s3", "simple storage service", "ebs storage", "ebs snapshot", "glacier",
                     "backup", "elastic file system", "efs")),
        ("Database", ("rds", "relational database", "dynamodb", "aurora", "redshift",
                       "elasticache", "documentdb")),
        ("Bandwidth", ("data transfer", "cloudfront", "nat gateway")),
        ("Network", ("elastic load balancing", "load balancer", "virtual private cloud", "vpc",
                     "route 53", "direct connect", "network interface", "elastic ip", "waf",
                     "api gateway")),
        ("Monitoring & Mgmt", ("cloudwatch", "cloudtrail", "config", "systems manager", "x-ray",
                                "cost explorer", "secrets manager", "key management")),
        ("Compute", ("ec2", "elastic compute cloud", "fargate", "lambda", "elastic container service",
                     "ecs", "elastic kubernetes", "eks", "batch", "lightsail", "sagemaker", "glue",
                     "elastic mapreduce", "opensearch", "elasticsearch", "athena")),
    ],
    "azure": [
        ("Storage", ("storage", "backup", "netapp files")),
        ("Database", ("database for mysql", "database for postgresql", "cosmos db", "sql database")),
        ("Bandwidth", ("bandwidth", "content delivery network")),
        ("Network", ("application gateway", "virtual network", "load balancer", "vpn gateway",
                     "nat gateway", "traffic manager", "azure dns", "azure bastion",
                     "network watcher", "api management", "service bus", "event hubs",
                     "microsoft entra", "active directory", "key vault")),
        ("Monitoring & Mgmt", ("ddos protection", "defender for cloud", "log analytics",
                                "azure monitor", "grafana")),
        # Verified against the real ServiceFamily dimension (not guessed): Foundry
        # Tools/Models -> "AI + Machine Learning", Cognitive Search -> "Web" --
        # both would have landed in "Compute" under the old keyword-only guess.
        ("AI + Machine Learning", ("foundry",)),
        ("Web", ("cognitive search",)),
        ("Compute", ("virtual machines", "virtual machine licenses", "container instances",
                     "container registry", "app service", "functions", "logic apps",
                     "bing services")),
    ],
    "gcp": [
        ("Storage", ("cloud storage", "storage transfer", "filestore", "persistent disk")),
        ("Database", ("cloud sql", "bigquery", "firestore", "bigtable", "spanner", "memorystore")),
        ("Bandwidth", ("network egress", "cloud cdn", "networking")),
        ("Network", ("cloud load balancing", "cloud vpn", "cloud interconnect", "cloud dns",
                     "cloud nat", "virtual private cloud", "cloud armor")),
        ("Monitoring & Mgmt", ("cloud logging", "cloud monitoring", "cloud trace", "secret manager",
                                "identity and access management", "vm manager")),
        ("AI / ML APIs", ("vertex ai", "gemini", "translate", "text-to-speech", "speech-to-text",
                          "vision api", "natural language", "custom search", "document ai",
                          "video intelligence", "dialogflow")),
        ("Compute", ("compute engine", "kubernetes engine", "cloud run", "app engine",
                     "cloud functions", "batch")),
    ],
}


def _adv_cost_group(service_name: str, cloud_provider: str = "aws") -> str:
    s = (service_name or "").lower()
    rules = _ADV_COST_GROUP_RULES.get((cloud_provider or "aws").lower(), _ADV_COST_GROUP_RULES["aws"])
    for group, keywords in rules:
        if any(k in s for k in keywords):
            return group
    return "Other"


# Microsoft's own ServiceFamily taxonomy (azure_fetcher.py now pulls this live
# per service via the Cost Management API into cost_data.meter_category for
# Azure rows going forward). Rows synced before that change still carry the
# old placeholder (meter_category == service_name), which won't match this
# set, so those rows correctly fall back to the keyword-based _adv_cost_group
# guess below rather than being mis-labeled with their own service name.
_AZURE_KNOWN_SERVICE_FAMILIES = {
    "Compute", "Storage", "Databases", "Networking", "Web", "Containers",
    "Analytics", "AI + Machine Learning", "Internet of Things", "Integration",
    "Identity", "Security", "Management and Governance", "Migration", "Mobile",
    "Media", "Developer Tools", "Hybrid", "SaaS", "Azure Marketplace Services",
    "Other",
}


def _adv_cost_group_azure(service_name: str, meter_category: str) -> str:
    if meter_category in _AZURE_KNOWN_SERVICE_FAMILIES:
        return meter_category
    return _adv_cost_group(service_name, "azure")


def get_advance_cost_report_data(tenant_id, subscription_id=None, date_from=None, date_to=None,
                                  reporting_currency=None, cloud_provider="aws"):
    """
    Line-item-ish feed for the Advance Cost report page: one row per
    day x service x region x resource, scoped to a single tenant/cloud.
    Built on top of query_costs()'s existing resource-level grouping rather
    than a new query, so it stays consistent with the Cost Data table.
    """
    # query_costs orders by date DESC, so a cap here silently drops the
    # *oldest* dates in the range once exceeded (see incident: Azure's high
    # resource cardinality blew past the old 20k cap and dropped the first
    # half of a 31-day month, under-reporting total cost by ~43%). Capped
    # high enough that realistic single-tenant/date-range queries never hit
    # it; `truncated` tells the caller when they did anyway.
    row_cap = 250000
    is_azure = (cloud_provider or "").lower() == "azure"
    filters = {
        "cloud_provider": cloud_provider,
        # Azure gets the finer "resource_detail" mode (adds meter_subcategory /
        # Usage Type to the grouping); AWS/GCP stay on "resource" unchanged.
        "group_by": "resource_detail" if is_azure else "resource",
        "limit": row_cap,
    }
    if subscription_id:
        filters["subscription_id"] = subscription_id
    if date_from:
        filters["date_from"] = date_from
    if date_to:
        filters["date_to"] = date_to

    rows = query_costs(filters, tenant_id=tenant_id, reporting_currency=reporting_currency)
    out = []
    for r in rows:
        cost = float(r.get("cost") or 0)
        svc = r.get("service_name") or "Unknown"
        cat = (_adv_cost_group_azure(svc, r.get("meter_category") or "") if is_azure
               else _adv_cost_group(svc, cloud_provider))
        out.append({
            "d": r.get("date"),
            "s": svc,
            "cat": cat,
            "ut": r.get("meter_subcategory") or "" if is_azure else "",
            "r": r.get("resource_group") or "unknown",
            "rt": r.get("resource_type") or "",
            "rn": r.get("resource_name") or "",
            "acct": r.get("subscription_id") or "",
            "c": round(cost, 6),
            "n": int(r.get("line_count") or 1),
        })
    return out, len(out) >= row_cap


def get_cost_total(filters=None, tenant_id=None, cloud_provider=None, reporting_currency=None):
    """Get total cost for current filters (without row limit)."""
    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency)
    query = f"SELECT SUM({_cost}) as total_cost, COUNT(*) as total_records FROM cost_data WHERE 1=1"
    params = []

    if filters:
        if filters.get("subscription_ids"):
            sub_ids = filters["subscription_ids"]
            placeholders = ",".join(["?"] * len(sub_ids))
            cond = f"subscription_id IN ({placeholders})"
            params.extend(sub_ids)
            if filters.get("include_blank_subscription"):
                cond = f"({cond} OR subscription_id IS NULL OR subscription_id='')"
            query += f" AND {cond}"
        elif filters.get("include_blank_subscription"):
            query += " AND (subscription_id IS NULL OR subscription_id='')"
        elif filters.get("subscription_id"):
            query += " AND subscription_id = ?"
            params.append(filters["subscription_id"])
        if filters.get("date_from"):
            query += " AND date >= ?"
            params.append(filters["date_from"])
        if filters.get("date_to"):
            query += " AND date <= ?"
            params.append(filters["date_to"])
        if filters.get("resource_groups"):
            vals = filters["resource_groups"]
            placeholders = ",".join(["?"] * len(vals))
            cond = f"resource_group IN ({placeholders})"
            params.extend(vals)
            if filters.get("include_blank_resource_group"):
                cond = f"({cond} OR resource_group IS NULL OR resource_group='')"
            query += f" AND {cond}"
        elif filters.get("include_blank_resource_group"):
            query += " AND (resource_group IS NULL OR resource_group='')"
        elif filters.get("resource_group"):
            query += " AND resource_group LIKE ?"
            params.append(f"%{filters['resource_group']}%")
        if filters.get("service_names"):
            vals = filters["service_names"]
            placeholders = ",".join(["?"] * len(vals))
            cond = f"service_name IN ({placeholders})"
            params.extend(vals)
            if filters.get("include_blank_service"):
                cond = f"({cond} OR service_name IS NULL OR service_name='')"
            query += f" AND {cond}"
        elif filters.get("include_blank_service"):
            query += " AND (service_name IS NULL OR service_name='')"
        elif filters.get("service_name"):
            query += " AND service_name = ?"
            params.append(filters['service_name'])
        if filters.get("resource_names"):
            vals = [v for v in filters["resource_names"] if v != "__RESERVATIONS__"]
            want_resv = "__RESERVATIONS__" in filters["resource_names"]
            conds = []
            if vals:
                placeholders = ",".join(["?"] * len(vals))
                conds.append(f"resource_name IN ({placeholders})")
                params.extend(vals)
            if want_resv:
                conds.append("LOWER(resource_type)='reservationorders'")
            if conds:
                query += " AND (" + " OR ".join(conds) + ")"
        if filters.get("resource_type"):
            query += " AND resource_type LIKE ?"
            params.append(f"%{filters['resource_type']}%")
        if filters.get("meter_categories"):
            vals = filters["meter_categories"]
            placeholders = ",".join(["?"] * len(vals))
            cond = f"meter_category IN ({placeholders})"
            params.extend(vals)
            if filters.get("include_blank_meter_category"):
                cond = f"({cond} OR meter_category IS NULL OR meter_category='')"
            query += f" AND {cond}"
        elif filters.get("include_blank_meter_category"):
            query += " AND (meter_category IS NULL OR meter_category='')"
        if filters.get("meter_category"):
            query += " AND meter_category LIKE ?"
            params.append(f"%{filters['meter_category']}%")
        if filters.get("search"):
            query += """ AND (resource_group LIKE ? OR service_name LIKE ?
                         OR resource_type LIKE ? OR resource_name LIKE ?
                         OR meter_category LIKE ?)"""
            s = f"%{filters['search']}%"
            params.extend([s, s, s, s, s])
        if filters.get("_extra_where"):
            query += " " + filters["_extra_where"]
            params.extend(filters.get("_extra_params") or [])

    if tenant_id is not None:
        query += " AND tenant_id = ?"
        params.append(tenant_id)

    if cloud_provider is not None:
        if isinstance(cloud_provider, (list, tuple, set)):
            cps = [c for c in cloud_provider if c]
            if cps:
                placeholders = ",".join(["?"] * len(cps))
                query += f" AND cloud_provider IN ({placeholders})"
                params.extend(cps)
        else:
            query += " AND cloud_provider = ?"
            params.append(cloud_provider)

    row = conn.execute(query, params).fetchone()
    conn.close()
    return {
        "total_cost": round((row["total_cost"] or 0), 2),
        "total_records": row["total_records"] or 0
    }


def get_cost_totals_by_subscription(filters=None, tenant_id=None, cloud_provider=None, reporting_currency=None):
    """Get total cost grouped by subscription for current filters (no subscription_id filter)."""
    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency, col="cd.cost", cur_col="cd.currency")
    query = f"""
        SELECT
            cd.subscription_id as subscription_id,
            cd.cloud_provider as cloud_provider,
            s.name as subscription_name,
            cp.name as provider_name,
            SUM({_cost}) as total_cost,
            COUNT(*) as total_records
        FROM cost_data cd
        LEFT JOIN subscriptions s ON s.subscription_id = cd.subscription_id
        LEFT JOIN cloud_providers cp ON cp.provider_id = cd.subscription_id
        WHERE 1=1
    """
    params = []

    if filters:
        if filters.get("subscription_ids"):
            vals = filters["subscription_ids"]
            placeholders = ",".join(["?"] * len(vals))
            cond = f"cd.subscription_id IN ({placeholders})"
            params.extend(vals)
            if filters.get("include_blank_subscription"):
                cond = f"({cond} OR cd.subscription_id IS NULL OR cd.subscription_id='')"
            query += f" AND {cond}"
        elif filters.get("include_blank_subscription"):
            query += " AND (cd.subscription_id IS NULL OR cd.subscription_id='')"
        if filters.get("date_from"):
            query += " AND cd.date >= ?"
            params.append(filters["date_from"])
        if filters.get("date_to"):
            query += " AND cd.date <= ?"
            params.append(filters["date_to"])
        if filters.get("resource_groups"):
            vals = filters["resource_groups"]
            placeholders = ",".join(["?"] * len(vals))
            cond = f"cd.resource_group IN ({placeholders})"
            params.extend(vals)
            if filters.get("include_blank_resource_group"):
                cond = f"({cond} OR cd.resource_group IS NULL OR cd.resource_group='')"
            query += f" AND {cond}"
        elif filters.get("include_blank_resource_group"):
            query += " AND (cd.resource_group IS NULL OR cd.resource_group='')"
        elif filters.get("resource_group"):
            query += " AND cd.resource_group LIKE ?"
            params.append(f"%{filters['resource_group']}%")
        if filters.get("service_names"):
            vals = filters["service_names"]
            placeholders = ",".join(["?"] * len(vals))
            cond = f"cd.service_name IN ({placeholders})"
            params.extend(vals)
            if filters.get("include_blank_service"):
                cond = f"({cond} OR cd.service_name IS NULL OR cd.service_name='')"
            query += f" AND {cond}"
        elif filters.get("include_blank_service"):
            query += " AND (cd.service_name IS NULL OR cd.service_name='')"
        elif filters.get("service_name"):
            query += " AND cd.service_name = ?"
            params.append(filters['service_name'])
        if filters.get("resource_names"):
            # Mirrors get_cost_total's handling, including the __RESERVATIONS__
            # pseudo-value. Without this the Total-by-Subscription panel ignored
            # a Resource filter entirely and showed unfiltered subscription
            # totals next to a filtered grid.
            vals = [v for v in filters["resource_names"] if v != "__RESERVATIONS__"]
            want_resv = "__RESERVATIONS__" in filters["resource_names"]
            conds = []
            if vals:
                placeholders = ",".join(["?"] * len(vals))
                conds.append(f"cd.resource_name IN ({placeholders})")
                params.extend(vals)
            if want_resv:
                conds.append("LOWER(cd.resource_type)='reservationorders'")
            if conds:
                query += " AND (" + " OR ".join(conds) + ")"
        if filters.get("resource_type"):
            query += " AND cd.resource_type LIKE ?"
            params.append(f"%{filters['resource_type']}%")
        if filters.get("meter_categories"):
            vals = filters["meter_categories"]
            placeholders = ",".join(["?"] * len(vals))
            cond = f"cd.meter_category IN ({placeholders})"
            params.extend(vals)
            if filters.get("include_blank_meter_category"):
                cond = f"({cond} OR cd.meter_category IS NULL OR cd.meter_category='')"
            query += f" AND {cond}"
        elif filters.get("include_blank_meter_category"):
            query += " AND (cd.meter_category IS NULL OR cd.meter_category='')"
        if filters.get("meter_category"):
            query += " AND cd.meter_category LIKE ?"
            params.append(f"%{filters['meter_category']}%")
        if filters.get("search"):
            query += """ AND (cd.resource_group LIKE ? OR cd.service_name LIKE ?
                              OR cd.resource_type LIKE ? OR cd.resource_name LIKE ?
                              OR cd.meter_category LIKE ?)"""
            s = f"%{filters['search']}%"
            params.extend([s, s, s, s, s])
        if filters.get("_extra_where"):
            # Must be built with prefix="cd." (build_client_sql_filter) — this
            # query joins subscriptions/cloud_providers, which also have a
            # subscription_id column, so an unqualified reference is ambiguous.
            query += " " + filters["_extra_where"]
            params.extend(filters.get("_extra_params") or [])

    if tenant_id is not None:
        query += " AND cd.tenant_id = ?"
        params.append(tenant_id)

    if cloud_provider is not None:
        query += " AND cd.cloud_provider = ?"
        params.append(cloud_provider)

    query += " GROUP BY cd.subscription_id, s.name, cp.name, cd.cloud_provider ORDER BY total_cost DESC"

    rows = conn.execute(query, params).fetchall()
    conn.close()

    cloud_icons = {"azure": "⊞", "aws": "⚙", "gcp": "◉"}
    result = []
    for r in rows:
        raw_id = r["subscription_id"] or ""
        cloud = r["cloud_provider"] or "azure"
        # Prefer registered name (Azure subscriptions → subscriptions table, AWS/GCP → cloud_providers table)
        if r["subscription_name"]:
            name = r["subscription_name"]
        elif r["provider_name"]:
            name = r["provider_name"]
        elif raw_id and raw_id.isdigit() and len(raw_id) > 6:
            label = "Project" if cloud == "gcp" else "Account"
            name = f"{label} ···{raw_id[-4:]}"
        else:
            name = raw_id[:24] or "Unknown"
        result.append({
            "subscription_id": raw_id,
            "subscription_name": f"{cloud_icons.get(cloud, '☁')} {name}",
            "cloud": cloud,
            "total_cost": round((r["total_cost"] or 0), 2),
            "total_records": r["total_records"] or 0,
        })
    return result


def get_cost_totals_by_service(filters=None, tenant_id=None, cloud_provider=None, reporting_currency=None):
    """Get total cost grouped by service_name for current filters."""
    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency)
    query = f"""
        SELECT
            service_name,
            SUM({_cost}) as total_cost,
            COUNT(*) as total_records
        FROM cost_data
        WHERE 1=1
    """
    params = []

    if filters:
        if filters.get("subscription_ids"):
            vals = filters["subscription_ids"]
            placeholders = ",".join(["?"] * len(vals))
            cond = f"subscription_id IN ({placeholders})"
            params.extend(vals)
            if filters.get("include_blank_subscription"):
                cond = f"({cond} OR subscription_id IS NULL OR subscription_id='')"
            query += f" AND {cond}"
        elif filters.get("include_blank_subscription"):
            query += " AND (subscription_id IS NULL OR subscription_id='')"
        if filters.get("date_from"):
            query += " AND date >= ?"
            params.append(filters["date_from"])
        if filters.get("date_to"):
            query += " AND date <= ?"
            params.append(filters["date_to"])
        if filters.get("resource_groups"):
            vals = filters["resource_groups"]
            placeholders = ",".join(["?"] * len(vals))
            query += f" AND resource_group IN ({placeholders})"
            params.extend(vals)
        if filters.get("search"):
            query += " AND (service_name LIKE ? OR resource_name LIKE ?)"
            s = f"%{filters['search']}%"
            params.extend([s, s])

    if tenant_id is not None:
        query += " AND tenant_id = ?"
        params.append(tenant_id)

    if cloud_provider is not None:
        query += " AND cloud_provider = ?"
        params.append(cloud_provider)

    query += " GROUP BY service_name ORDER BY total_cost DESC"

    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [{"service_name": r["service_name"] or "Unknown", "total_cost": round(r["total_cost"] or 0, 2), "total_records": r["total_records"] or 0} for r in rows]


def get_resource_detail(subscription_ids=None, service_name=None, date_from=None, date_to=None,
                        tenant_id=None, cloud_provider=None, reporting_currency=None):
    """Get cost breakdown by individual resource for a specific service/account."""
    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency, col="cd.cost", cur_col="cd.currency")
    query = f"""
        SELECT
            cd.resource_name,
            cd.resource_group,
            MAX(arn.display_name) as display_name,
            SUM({_cost}) as total_cost,
            COUNT(*) as total_records
        FROM cost_data cd
        LEFT JOIN aws_resource_names arn ON arn.resource_id = cd.resource_name
        WHERE 1=1
    """
    params = []

    if subscription_ids:
        placeholders = ",".join(["?"] * len(subscription_ids))
        query += f" AND cd.subscription_id IN ({placeholders})"
        params.extend(subscription_ids)
    if service_name:
        query += " AND cd.service_name = ?"
        params.append(service_name)
    if date_from:
        query += " AND cd.date >= ?"
        params.append(date_from)
    if date_to:
        query += " AND cd.date <= ?"
        params.append(date_to)
    if tenant_id is not None:
        query += " AND cd.tenant_id = ?"
        params.append(tenant_id)
    if cloud_provider is not None:
        query += " AND cd.cloud_provider = ?"
        params.append(cloud_provider)

    query += " GROUP BY cd.resource_name, cd.resource_group ORDER BY total_cost DESC LIMIT 500"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [
        {
            "resource_name": r["resource_name"] or "Unknown",
            "display_name": r["display_name"] or None,
            "region": r["resource_group"] or "-",
            "total_cost": round(r["total_cost"] or 0, 2),
            "total_records": r["total_records"] or 0,
        }
        for r in rows
    ]


# Cross-cloud commitment (Reserved Instances / Reservations / Savings Plans / CUDs)
# detector. Azure → resource_type 'reservationorders'; AWS → "Savings Plans" /
# "Reserved Instance" services; GCP → "Committed use" SKUs.
COMMITMENT_SQL = (
    "("
    " LOWER(COALESCE(resource_type,'')) LIKE '%reservation%'"
    " OR LOWER(COALESCE(resource_type,'')) LIKE '%savings%'"
    " OR LOWER(COALESCE(service_name,'')) LIKE '%savings plan%'"
    " OR LOWER(COALESCE(service_name,'')) LIKE '%reserved instance%'"
    " OR LOWER(COALESCE(service_name,'')) LIKE '%committed use%'"
    " OR LOWER(COALESCE(meter_category,'')) LIKE '%reservation%'"
    " OR LOWER(COALESCE(meter_category,'')) LIKE '%savings plan%'"
    " OR LOWER(COALESCE(meter_subcategory,'')) LIKE '%commitment%'"
    " OR LOWER(COALESCE(meter_subcategory,'')) LIKE '%committed use%'"
    ")"
)

# RG label that names commitment rows instead of leaving them blank.
COMMITMENT_LABEL = "Reservations / Commitments"


def _rg_commitment_label_sql(rg_col="resource_group"):
    return (f"CASE WHEN {COMMITMENT_SQL} THEN '{COMMITMENT_LABEL}' "
            f"ELSE COALESCE(NULLIF(TRIM({rg_col}),''),'(none)') END")


def _converted_cost_sql(reporting_currency, col="cost", cur_col="currency"):
    """SQL expression converting per-row `col` (in its native `cur_col`) to the
    given reporting currency. Returns plain `col` when reporting_currency is
    falsy, so existing callers are unaffected. col/cur_col allow table aliases
    (e.g. cd.cost / cd.currency in joined queries)."""
    if not reporting_currency:
        return col
    try:
        from currency import get_rates
        rates = get_rates()
        rep = reporting_currency.upper()
        rep_rate = rates.get(rep)
        if not rep_rate:
            return col
        whens = []
        for code, rate in rates.items():
            if not rate:
                continue
            factor = rep_rate / rate  # native cost × factor → reporting currency
            whens.append(f"WHEN '{code}' THEN {col} * {factor:.10f}")
        return f"CASE UPPER(COALESCE({cur_col},'USD')) " + " ".join(whens) + f" ELSE {col} END"
    except Exception:
        return col


def get_summary(group_by="service_name", date_from=None, date_to=None, subscription_id=None, tenant_id=None, cloud_provider=None, reporting_currency=None):
    conn = get_db()
    valid_groups = ["service_name", "resource_group", "resource_type", "meter_category", "date"]
    if group_by not in valid_groups:
        group_by = "service_name"

    _cost = _converted_cost_sql(reporting_currency)
    query = f"""
        SELECT {group_by}, SUM({_cost}) as total_cost, COUNT(*) as record_count,
               MAX(currency) as currency
        FROM cost_data WHERE 1=1
    """
    params = []
    if subscription_id:
        query += " AND subscription_id = ?"
        params.append(subscription_id)
    if date_from:
        query += " AND date >= ?"
        params.append(date_from)
    if date_to:
        query += " AND date <= ?"
        params.append(date_to)
    if tenant_id is not None:
        query += " AND tenant_id = ?"
        params.append(tenant_id)
    if cloud_provider:
        query += " AND cloud_provider = ?"
        params.append(cloud_provider)

    query += f" GROUP BY {group_by} ORDER BY total_cost DESC"

    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_daily_trend(date_from=None, date_to=None, resource_group=None, service_name=None, subscription_id=None, tenant_id=None, cloud_provider=None, reporting_currency=None):
    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency)
    query = f"""
        SELECT SUBSTR(date, 1, 10) AS date, SUM({_cost}) as total_cost, MAX(currency) as currency
        FROM cost_data WHERE 1=1
    """
    params = []
    if subscription_id:
        query += " AND subscription_id = ?"
        params.append(subscription_id)
    if date_from:
        query += " AND SUBSTR(date, 1, 10) >= ?"
        params.append(date_from)
    if date_to:
        query += " AND SUBSTR(date, 1, 10) <= ?"
        params.append(date_to)
    if resource_group:
        query += " AND resource_group LIKE ?"
        params.append(f"%{resource_group}%")
    if service_name:
        query += " AND service_name = ?"
        params.append(service_name)
    if tenant_id is not None:
        query += " AND tenant_id = ?"
        params.append(tenant_id)
    if cloud_provider is not None:
        query += " AND cloud_provider = ?"
        params.append(cloud_provider)

    query += " GROUP BY SUBSTR(date, 1, 10) ORDER BY date ASC"

    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_comparison_data(group_by, date_from_1, date_to_1, date_from_2, date_to_2, subscription_id=None, resource_groups=None, tenant_id=None, cloud_provider=None, subscription_ids=None, reporting_currency=None):
    """Get cost grouped by a dimension for two periods side-by-side."""
    conn = get_db()
    valid_groups = ["service_name", "resource_group", "meter_category", "subscription_id", "resource_name"]
    if group_by not in valid_groups:
        group_by = "service_name"

    _cost = _converted_cost_sql(reporting_currency)
    _name = _rg_commitment_label_sql() if group_by == "resource_group" else group_by
    query = f"""
        SELECT
            {_name} as name,
            SUM(CASE WHEN date >= ? AND date <= ? THEN {_cost} ELSE 0 END) as period1_cost,
            SUM(CASE WHEN date >= ? AND date <= ? THEN {_cost} ELSE 0 END) as period2_cost,
            SUM({_cost}) as total_cost
        FROM cost_data
    """
    query += " WHERE ((date >= ? AND date <= ?) OR (date >= ? AND date <= ?))"
    if subscription_ids:
        placeholders = ','.join('?' for _ in subscription_ids)
        query += f" AND subscription_id IN ({placeholders})"
    elif subscription_id:
        query += " AND subscription_id = ?"
    if resource_groups:
        placeholders = ','.join('?' for _ in resource_groups)
        query += f" AND resource_group IN ({placeholders})"
    if tenant_id is not None:
        query += " AND tenant_id = ?"
    if cloud_provider:
        query += " AND cloud_provider = ?"
    query += f" GROUP BY {_name} ORDER BY total_cost DESC"
    params = [
        date_from_1, date_to_1,
        date_from_2, date_to_2,
        date_from_1, date_to_1,
        date_from_2, date_to_2,
    ]
    if subscription_ids:
        params.extend(subscription_ids)
    elif subscription_id:
        params.append(subscription_id)
    if resource_groups:
        params.extend(resource_groups)
    if tenant_id is not None:
        params.append(tenant_id)
    if cloud_provider:
        params.append(cloud_provider)
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_comparison_data_multi(group_by, periods, subscription_id=None, resource_groups=None, tenant_id=None, cloud_provider=None, subscription_ids=None, reporting_currency=None):
    """Get cost grouped by a dimension for 2–6 periods side-by-side.
    periods: list of (date_from, date_to) strings, same length as number of periods."""
    conn = get_db()
    valid_groups = ["service_name", "resource_group", "meter_category", "subscription_id", "resource_name"]
    if group_by not in valid_groups:
        group_by = "service_name"

    n = len(periods)
    if n < 2 or n > 6:
        conn.close()
        return []

    _cost = _converted_cost_sql(reporting_currency)
    _name = _rg_commitment_label_sql() if group_by == "resource_group" else group_by
    case_cols = ", ".join(
        f"SUM(CASE WHEN date >= ? AND date <= ? THEN {_cost} ELSE 0 END) as p{i}" for i in range(n)
    )
    date_or = " OR ".join("(date >= ? AND date <= ?)" for _ in periods)

    query = f"""
        SELECT
            {_name} as name,
            {case_cols},
            SUM({_cost}) as total_cost
        FROM cost_data
        WHERE ({date_or})
    """
    if subscription_ids:
        placeholders = ",".join("?" for _ in subscription_ids)
        query += f" AND subscription_id IN ({placeholders})"
    elif subscription_id:
        query += " AND subscription_id = ?"
    if resource_groups:
        placeholders = ",".join("?" for _ in resource_groups)
        query += f" AND resource_group IN ({placeholders})"
    if tenant_id is not None:
        query += " AND tenant_id = ?"
    if cloud_provider:
        query += " AND cloud_provider = ?"
    query += f" GROUP BY {_name} ORDER BY total_cost DESC"

    params = []
    for df, dt in periods:
        params.extend([df, dt])
    for df, dt in periods:
        params.extend([df, dt])
    if subscription_ids:
        params.extend(subscription_ids)
    elif subscription_id:
        params.append(subscription_id)
    if resource_groups:
        params.extend(resource_groups)
    if tenant_id is not None:
        params.append(tenant_id)
    if cloud_provider:
        params.append(cloud_provider)

    rows = conn.execute(query, params).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        name = d["name"]
        costs = [float(d[f"p{i}"] or 0) for i in range(n)]
        out.append({"name": name, "costs": costs, "total_cost": float(d["total_cost"] or 0)})
    return out


def get_comparison_drilldown(group_by, group_value, date_from_1, date_to_1, date_from_2, date_to_2, subscription_id=None, resource_groups=None, tenant_id=None, reporting_currency=None):
    """Get detailed breakdown for a specific item (e.g. a specific RG) across two periods.
    Returns sub-items grouped by the other dimensions."""
    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency)

    # Determine sub-group columns based on what we're drilling into.
    # "Resources" (resource_name) shows individual buckets/instances/databases
    # where resource-level billing detail exists (AWS CUR, Azure, GCP detailed).
    if group_by == "resource_group":
        sub_groups = [
            ("resource_name", "Resources"),
            ("service_name", "Service"),
            ("meter_category", "Meter Category"),
        ]
    elif group_by == "service_name":
        sub_groups = [
            ("resource_name", "Resources"),
            ("resource_group", "Resource Group"),
            ("meter_category", "Meter Category"),
        ]
    else:  # meter_category
        sub_groups = [
            ("resource_name", "Resources"),
            ("service_name", "Service"),
            ("resource_group", "Resource Group"),
        ]

    result = {}
    for sub_col, sub_label in sub_groups:
        query = f"""
            SELECT
                {sub_col} as name,
                SUM(CASE WHEN date >= ? AND date <= ? THEN {_cost} ELSE 0 END) as period1_cost,
                SUM(CASE WHEN date >= ? AND date <= ? THEN {_cost} ELSE 0 END) as period2_cost,
                SUM({_cost}) as total_cost
            FROM cost_data
            WHERE {group_by} = ?
              AND ((date >= ? AND date <= ?) OR (date >= ? AND date <= ?))
        """
        if subscription_id:
            query += " AND subscription_id = ?"
        if resource_groups:
            placeholders = ','.join('?' for _ in resource_groups)
            query += f" AND resource_group IN ({placeholders})"
        if tenant_id is not None:
            query += " AND tenant_id = ?"
        query += f" GROUP BY {sub_col} ORDER BY total_cost DESC"
        params = [
            date_from_1, date_to_1,
            date_from_2, date_to_2,
            group_value,
            date_from_1, date_to_1,
            date_from_2, date_to_2,
        ]
        if subscription_id:
            params.append(subscription_id)
        if resource_groups:
            params.extend(resource_groups)
        if tenant_id is not None:
            params.append(tenant_id)
        rows = conn.execute(query, params).fetchall()
        result[sub_label] = [dict(r) for r in rows]

    # Also get daily trend for this item in both periods
    daily_query = f"""
        SELECT date, SUM({_cost}) as total_cost
        FROM cost_data
        WHERE {group_by} = ?
          AND ((date >= ? AND date <= ?) OR (date >= ? AND date <= ?))
    """
    if subscription_id:
        daily_query += " AND subscription_id = ?"
    if resource_groups:
        placeholders = ','.join('?' for _ in resource_groups)
        daily_query += f" AND resource_group IN ({placeholders})"
    if tenant_id is not None:
        daily_query += " AND tenant_id = ?"
    daily_query += " GROUP BY date ORDER BY date ASC"
    daily_params = [group_value, date_from_1, date_to_1, date_from_2, date_to_2]
    if subscription_id:
        daily_params.append(subscription_id)
    if resource_groups:
        daily_params.extend(resource_groups)
    if tenant_id is not None:
        daily_params.append(tenant_id)
    daily_rows = conn.execute(daily_query, daily_params).fetchall()
    result["daily_trend"] = [dict(r) for r in daily_rows]

    conn.close()
    return result


def get_comparison_drilldown_multi(group_by, group_value, periods, subscription_id=None, resource_groups=None, tenant_id=None, reporting_currency=None):
    """Drilldown for 2–6 periods: sub-groups and daily trend for one group value."""
    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency)
    n = len(periods)
    if n < 2 or n > 6:
        conn.close()
        return {}

    if group_by == "resource_group":
        sub_groups = [
            ("resource_name", "Resources"),
            ("service_name", "Service"),
            ("meter_category", "Meter Category"),
        ]
    elif group_by == "service_name":
        sub_groups = [
            ("resource_name", "Resources"),
            ("resource_group", "Resource Group"),
            ("meter_category", "Meter Category"),
        ]
    else:
        sub_groups = [
            ("resource_name", "Resources"),
            ("service_name", "Service"),
            ("resource_group", "Resource Group"),
        ]

    case_cols = ", ".join(
        f"SUM(CASE WHEN date >= ? AND date <= ? THEN {_cost} ELSE 0 END) as p{i}" for i in range(n)
    )
    date_or = " OR ".join("(date >= ? AND date <= ?)" for _ in periods)

    def params_for_subquery():
        p = []
        for df, dt in periods:
            p.extend([df, dt])
        p.append(group_value)
        for df, dt in periods:
            p.extend([df, dt])
        if subscription_id:
            p.append(subscription_id)
        if resource_groups:
            p.extend(resource_groups)
        if tenant_id is not None:
            p.append(tenant_id)
        return p

    result = {}
    for sub_col, sub_label in sub_groups:
        query = f"""
            SELECT
                {sub_col} as name,
                {case_cols},
                SUM({_cost}) as total_cost
            FROM cost_data
            WHERE {group_by} = ?
              AND ({date_or})
        """
        if subscription_id:
            query += " AND subscription_id = ?"
        if resource_groups:
            placeholders = ",".join("?" for _ in resource_groups)
            query += f" AND resource_group IN ({placeholders})"
        if tenant_id is not None:
            query += " AND tenant_id = ?"
        query += f" GROUP BY {sub_col} ORDER BY total_cost DESC"
        rows = conn.execute(query, params_for_subquery()).fetchall()
        result[sub_label] = []
        for r in rows:
            d = dict(r)
            costs = [float(d[f"p{i}"] or 0) for i in range(n)]
            result[sub_label].append({"name": d["name"], "costs": costs, "total_cost": float(d["total_cost"] or 0)})

    daily_query = f"""
        SELECT date, SUM({_cost}) as total_cost
        FROM cost_data
        WHERE {group_by} = ?
          AND ({date_or})
    """
    if subscription_id:
        daily_query += " AND subscription_id = ?"
    if resource_groups:
        placeholders = ",".join("?" for _ in resource_groups)
        daily_query += f" AND resource_group IN ({placeholders})"
    if tenant_id is not None:
        daily_query += " AND tenant_id = ?"
    daily_query += " GROUP BY date ORDER BY date ASC"
    daily_params = [group_value]
    for df, dt in periods:
        daily_params.extend([df, dt])
    if subscription_id:
        daily_params.append(subscription_id)
    if resource_groups:
        daily_params.extend(resource_groups)
    if tenant_id is not None:
        daily_params.append(tenant_id)
    daily_rows = conn.execute(daily_query, daily_params).fetchall()
    result["daily_trend"] = [dict(r) for r in daily_rows]

    conn.close()
    return result


def get_weekly_breakdown(group_by, date_from=None, date_to=None, subscription_id=None, resource_groups=None, tenant_id=None, reporting_currency=None):
    """Get cost grouped by week and a dimension."""
    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency)
    valid_groups = ["service_name", "resource_group", "meter_category"]
    if group_by not in valid_groups:
        group_by = "service_name"

    query = f"""
        SELECT
            {_week_group_expr()} as week,
            MIN(date) as week_start,
            MAX(date) as week_end,
            {group_by} as name,
            SUM({_cost}) as total_cost
        FROM cost_data
        WHERE 1=1
    """
    params = []
    if subscription_id:
        query += " AND subscription_id = ?"
        params.append(subscription_id)
    if date_from:
        query += " AND date >= ?"
        params.append(date_from)
    if date_to:
        query += " AND date <= ?"
        params.append(date_to)
    if resource_groups:
        placeholders = ','.join('?' for _ in resource_groups)
        query += f" AND resource_group IN ({placeholders})"
        params.extend(resource_groups)
    if tenant_id is not None:
        query += " AND tenant_id = ?"
        params.append(tenant_id)

    query += f" GROUP BY week, {group_by} ORDER BY week ASC, total_cost DESC"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_available_periods(subscription_id=None, subscription_ids=None, cloud_provider=None, tenant_id=None, reporting_currency=None):
    """Get list of available months and weeks for comparison dropdowns."""
    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency)
    month_query = f"""
        SELECT {_month_group_expr()} as month, MIN(date) as start_date, MAX(date) as end_date,
               SUM({_cost}) as total_cost
        FROM cost_data
    """
    week_query = f"""
        SELECT {_week_group_expr()} as week, MIN(date) as start_date, MAX(date) as end_date,
               SUM({_cost}) as total_cost
        FROM cost_data
    """
    conditions = []
    params = []
    if subscription_ids:
        placeholders = ",".join(["?"] * len(subscription_ids))
        conditions.append(f"subscription_id IN ({placeholders})")
        params.extend(subscription_ids)
    elif subscription_id:
        conditions.append("subscription_id = ?")
        params.append(subscription_id)
    if cloud_provider:
        conditions.append("cloud_provider = ?")
        params.append(cloud_provider)
    if tenant_id is not None:
        conditions.append("tenant_id = ?")
        params.append(tenant_id)
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    month_query += where + " GROUP BY month ORDER BY month ASC"
    week_query += where + " GROUP BY week ORDER BY week ASC"
    months = conn.execute(month_query, params).fetchall()
    weeks = conn.execute(week_query, params).fetchall()
    conn.close()
    return {
        "months": [dict(r) for r in months],
        "weeks": [dict(r) for r in weeks]
    }


def get_distinct_values(column, subscription_id=None, subscription_ids=None, cloud_provider=None, tenant_id=None, limit=None, search=None):
    """`search` does a server-side substring match. Needed because the
    resource_name list is capped (high cardinality -- one tenant has 324k
    distinct values against a 1000-row cap), so a browser-side filter over the
    pre-loaded slice can only ever search the alphabetically-first 0.3% and
    silently finds nothing for everything else."""
    conn = get_db()
    valid = ["resource_group", "service_name", "resource_type", "meter_category", "resource_name"]
    if column not in valid:
        return []
    conditions = [f"{column} IS NOT NULL", f"TRIM({column}) != ''"]
    params = []
    if column == "resource_name":
        # Bare-GUID resource names (reservation orders, ephemeral container
        # groups, etc.) flood the list and aren't useful filter targets — exclude
        # anything starting with a GUID. The free-text Search box still finds them.
        conditions.append(_not_guid_prefix_expr("resource_name"))
    if subscription_ids:
        placeholders = ",".join(["?"] * len(subscription_ids))
        conditions.append(f"subscription_id IN ({placeholders})")
        params.extend(subscription_ids)
    elif subscription_id:
        conditions.append("subscription_id = ?")
        params.append(subscription_id)
    if cloud_provider:
        conditions.append("cloud_provider = ?")
        params.append(cloud_provider)
    if tenant_id is not None:
        conditions.append("tenant_id = ?")
        params.append(tenant_id)
    if search:
        conditions.append(f"LOWER({column}) LIKE ?")
        params.append(f"%{str(search).lower()}%")
    where = " AND ".join(conditions)
    query = f"SELECT DISTINCT {column} FROM cost_data WHERE {where} ORDER BY {column}"
    if limit:
        query += f" LIMIT {int(limit)}"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [r[0] for r in rows]


def get_custom_cost(subscription_id=None, subscription_ids=None, resource_groups=None, services=None, date_from=None, date_to=None, tenant_id=None, cloud_provider=None, reporting_currency=None, client_id=None):
    """Calculate cost for a custom combination of subscriptions, RGs, and services.

    When client_id is given, scope to that client's saved cost mappings (OR'd, the
    same way the Clients page computes a client's spend) instead of the manual
    subscription/RG/service AND filters.
    """
    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency)
    _base_cost = f"SUM({_cost}) as total_cost, COUNT(*) as records"
    query = f"SELECT {_base_cost} FROM cost_data WHERE 1=1"
    params = []

    if client_id:
        # Client mappings are OR'd (account OR project OR these RGs ...), unlike the
        # manual AND filters — so a multi-cloud client doesn't collapse to $0.
        clause, cparams = build_client_sql_filter(client_id)
        if clause:
            query += " " + clause
            params.extend(cparams)
    else:
        if subscription_ids and len(subscription_ids) > 0:
            placeholders = ",".join(["?"] * len(subscription_ids))
            query += f" AND subscription_id IN ({placeholders})"
            params.extend(subscription_ids)
        elif subscription_id:
            query += " AND subscription_id = ?"
            params.append(subscription_id)
        if resource_groups:
            # A resource group may be plain, or scoped to a subscription as
            # "<subscription_id><SEP><resource_group>" when the same RG name exists in
            # more than one subscription. Expand each into the right condition, OR'd.
            rg_conds, rg_params = [], []
            for rg in resource_groups:
                if rg and _MAP_SUBSEP in rg:
                    sub_id, name = rg.split(_MAP_SUBSEP, 1)
                    rg_conds.append("(subscription_id = ? AND LOWER(resource_group) = LOWER(?))")
                    rg_params.extend([sub_id, name])
                else:
                    rg_conds.append("LOWER(resource_group) = LOWER(?)")
                    rg_params.append(rg)
            query += " AND (" + " OR ".join(rg_conds) + ")"
            params.extend(rg_params)
        if services:
            placeholders = ",".join(["?"] * len(services))
            query += f" AND service_name IN ({placeholders})"
            params.extend(services)
    if date_from:
        query += " AND date >= ?"
        params.append(date_from)
    if date_to:
        query += " AND date <= ?"
        params.append(date_to)
    if tenant_id is not None:
        query += " AND tenant_id = ?"
        params.append(tenant_id)
    if cloud_provider is not None and not client_id:
        if isinstance(cloud_provider, (list, tuple, set)):
            cps = [c for c in cloud_provider if c]
            if cps:
                placeholders = ",".join(["?"] * len(cps))
                query += f" AND cloud_provider IN ({placeholders})"
                params.extend(cps)
        else:
            query += " AND cloud_provider = ?"
            params.append(cloud_provider)

    row = conn.execute(query, params).fetchone()
    total = round((row["total_cost"] or 0), 2)
    records = row["records"] or 0

    # Breakdown by RG
    rg_query = query.replace(_base_cost,
                              f"resource_group, {_base_cost}")
    rg_query += " GROUP BY resource_group ORDER BY total_cost DESC"
    rg_rows = conn.execute(rg_query, params).fetchall()

    # Breakdown by service (tagged with cloud_provider so a multi-cloud report
    # doesn't merge same-named services across clouds, and so callers can show
    # a per-row cloud icon)
    svc_query = query.replace(_base_cost,
                               f"service_name, cloud_provider, {_base_cost}")
    svc_query += " GROUP BY service_name, cloud_provider ORDER BY total_cost DESC"
    svc_rows = conn.execute(svc_query, params).fetchall()

    # Breakdown by cloud provider (current period totals for a multi-cloud summary)
    cloud_query = query.replace(_base_cost, f"cloud_provider, {_base_cost}")
    cloud_query += " GROUP BY cloud_provider ORDER BY total_cost DESC"
    cloud_rows = conn.execute(cloud_query, params).fetchall()

    # Daily trend
    trend_query = query.replace(_base_cost,
                                 f"date, SUM({_cost}) as total_cost")
    trend_query += " GROUP BY date ORDER BY date ASC"
    trend_rows = conn.execute(trend_query, params).fetchall()

    # Breakdown by logical Azure resource (sums all meter lines for that resource)
    res_query = query.replace(
        _base_cost,
        "resource_group, COALESCE(resource_type,'') as resource_type, COALESCE(resource_name,'') as resource_name, "
        + _base_cost,
    )
    res_query += (
        " GROUP BY resource_group, COALESCE(resource_type,''), COALESCE(resource_name,'') "
        "ORDER BY total_cost DESC LIMIT 500"
    )
    res_rows = conn.execute(res_query, params).fetchall()
    by_resource_truncated = len(res_rows) >= 500

    conn.close()
    return {
        "total_cost": total,
        "total_records": records,
        "by_rg": [{"name": r["resource_group"] or "Unknown", "cost": round(r["total_cost"], 2), "records": r["records"]} for r in rg_rows],
        "by_service": [{"name": r["service_name"] or "Unknown", "cloud": r["cloud_provider"] or "unknown", "cost": round(r["total_cost"], 2), "records": r["records"]} for r in svc_rows],
        "by_cloud": [{"cloud": r["cloud_provider"] or "unknown", "cost": round(r["total_cost"], 2), "records": r["records"]} for r in cloud_rows],
        "by_resource": [
            {
                "resource_group": r["resource_group"] or "Unknown",
                "resource_type": r["resource_type"] or "",
                "resource_name": r["resource_name"] or "",
                "cost": round(r["total_cost"], 2),
                "records": r["records"],
            }
            for r in res_rows
        ],
        "by_resource_truncated": by_resource_truncated,
        "daily_trend": [{"date": r["date"], "cost": round(r["total_cost"], 2)} for r in trend_rows],
    }


def save_custom_report(data, tenant_id=1):
    conn = get_db()
    conn.execute(
        """INSERT INTO custom_reports (name, recipients, filters, sections, schedule, schedule_day, schedule_hour, schedule_minute, schedule_tz, enabled, tenant_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (data["name"], data.get("recipients", ""),
         json.dumps(data.get("filters", {})),
         json.dumps(data.get("sections", ["summary", "by_service", "by_rg", "trend"])),
         data.get("schedule", "none"),
         data.get("schedule_day", 1),
         data.get("schedule_hour", 8),
         data.get("schedule_minute", 0),
         data.get("schedule_tz", "UTC"),
         1 if data.get("enabled") else 0,
         tenant_id)
    )
    conn.commit()
    rid = conn.execute(_last_insert_id_sql()).fetchone()[0]
    conn.close()
    return rid


def get_custom_reports(tenant_id=1):
    conn = get_db()
    rows = conn.execute("SELECT * FROM custom_reports WHERE tenant_id=? ORDER BY updated_at DESC", (tenant_id,)).fetchall()
    conn.close()
    result = []
    for r in rows:
        d = dict(r)
        try:
            d["filters"] = json.loads(d["filters"])
        except Exception:
            d["filters"] = {}
        try:
            d["sections"] = json.loads(d["sections"])
        except Exception:
            d["sections"] = []
        d["enabled"] = bool(d.get("enabled", 0))
        result.append(d)
    return result


def get_custom_report(rid, tenant_id=None):
    conn = get_db()
    if tenant_id is not None:
        row = conn.execute("SELECT * FROM custom_reports WHERE id=? AND tenant_id=?", (rid, tenant_id)).fetchone()
    else:
        row = conn.execute("SELECT * FROM custom_reports WHERE id=?", (rid,)).fetchone()
    conn.close()
    if not row:
        return None
    d = dict(row)
    try:
        d["filters"] = json.loads(d["filters"])
    except Exception:
        d["filters"] = {}
    try:
        d["sections"] = json.loads(d["sections"])
    except Exception:
        d["sections"] = []
    d["enabled"] = bool(d.get("enabled", 0))
    return d


def update_custom_report(rid, data, tenant_id=None):
    conn = get_db()
    fields = []
    params = []
    allowed = ["name", "recipients", "filters", "sections", "schedule",
               "schedule_day", "schedule_hour", "schedule_minute", "schedule_tz", "enabled", "last_sent"]
    for key in allowed:
        if key in data:
            val = data[key]
            if key in ("filters", "sections") and isinstance(val, (dict, list)):
                val = json.dumps(val)
            elif key == "enabled":
                val = 1 if val else 0
            fields.append(f"{key}=?")
            params.append(val)
    if not fields:
        conn.close()
        return
    fields.append("updated_at=CURRENT_TIMESTAMP")
    params.append(rid)
    query = f"UPDATE custom_reports SET {', '.join(fields)} WHERE id=?"
    if tenant_id is not None:
        query += " AND tenant_id=?"
        params.append(tenant_id)
    conn.execute(query, params)
    conn.commit()
    conn.close()


def delete_custom_report(rid, tenant_id=None):
    conn = get_db()
    if tenant_id is not None:
        conn.execute("DELETE FROM custom_reports WHERE id=? AND tenant_id=?", (rid, tenant_id))
    else:
        conn.execute("DELETE FROM custom_reports WHERE id=?", (rid,))
    conn.commit()
    conn.close()


def get_email_settings(tenant_id=1):
    conn = get_db()
    row = conn.execute("SELECT * FROM email_settings WHERE tenant_id=?", (tenant_id,)).fetchone()
    if not row:
        conn.execute(_insert_ignore_single_col_sql("email_settings", "tenant_id"), (tenant_id,))
        conn.commit()
        row = conn.execute("SELECT * FROM email_settings WHERE tenant_id=?", (tenant_id,)).fetchone()
    conn.close()
    if not row:
        return {}
    d = dict(row)
    d["smtp_use_tls"] = bool(d.get("smtp_use_tls", 1))
    d["enabled"] = bool(d.get("enabled", 0))
    d["recipients"] = d.get("recipients", "")
    d["report_date_range"] = d.get("report_date_range") or "this_month"
    d["report_date_from"] = d.get("report_date_from") or ""
    d["report_date_to"] = d.get("report_date_to") or ""
    d["report_cloud_provider"] = d.get("report_cloud_provider") or ""
    try:
        d["report_sections"] = json.loads(d.get("report_sections", "[]"))
    except Exception:
        d["report_sections"] = ["summary", "subscriptions", "top_services", "top_rgs", "trend"]
    return d


def update_email_settings(settings, tenant_id=1):
    conn = get_db()
    conn.execute(_insert_ignore_single_col_sql("email_settings", "tenant_id"), (tenant_id,))
    fields = []
    params = []
    allowed = ["smtp_host", "smtp_port", "smtp_user", "smtp_password", "smtp_from",
               "smtp_use_tls", "recipients", "schedule", "schedule_day", "schedule_hour",
               "schedule_minute", "schedule_tz", "report_date_range", "report_date_from", "report_date_to",
               "report_cloud_provider", "report_sections", "enabled"]
    for key in allowed:
        if key in settings:
            val = settings[key]
            if key == "smtp_use_tls" or key == "enabled":
                val = 1 if val else 0
            elif key == "report_sections":
                val = json.dumps(val) if isinstance(val, list) else val
            fields.append(f"{key}=?")
            params.append(val)

    if not fields:
        conn.commit()
        conn.close()
        return
    fields.append("updated_at=CURRENT_TIMESTAMP")
    params.append(tenant_id)
    conn.execute(f"UPDATE email_settings SET {', '.join(fields)} WHERE tenant_id=?", params)
    conn.commit()
    conn.close()


def get_integration_settings(tenant_id=1):
    conn = get_db()
    row = conn.execute("SELECT * FROM integration_settings WHERE tenant_id=?", (tenant_id,)).fetchone()
    if not row:
        conn.execute(_insert_ignore_single_col_sql("integration_settings", "tenant_id"), (tenant_id,))
        conn.commit()
        row = conn.execute("SELECT * FROM integration_settings WHERE tenant_id=?", (tenant_id,)).fetchone()
    conn.close()
    if not row:
        return {}
    d = dict(row)
    for k in ("jira_enabled", "bitbucket_enabled", "cursor_enabled", "openai_enabled",
              "twilio_enabled", "sendgrid_enabled"):
        d[k] = bool(d.get(k, 0))
    # Normalize Cursor accounts into a list [{name, api_key}]. Back-compat: a single
    # legacy cursor_api_key becomes one account named "Cursor Team".
    accounts = []
    raw = (d.get("cursor_accounts") or "").strip()
    if raw:
        try:
            for a in (json.loads(raw) or []):
                nm = (a.get("name") or "").strip()
                key = (a.get("api_key") or "").strip()
                if key:
                    accounts.append({"name": nm or "Cursor Team", "api_key": key})
        except Exception:
            accounts = []
    if not accounts and (d.get("cursor_api_key") or "").strip():
        accounts = [{"name": "Cursor Team", "api_key": d["cursor_api_key"].strip()}]
    d["cursor_accounts"] = accounts
    # Normalize OpenAI accounts into a list [{name, api_key, org_id}]. Back-compat: a
    # single legacy openai_api_key becomes one account (named after the org id / "OpenAI").
    oai = []
    raw_o = (d.get("openai_accounts") or "").strip()
    if raw_o:
        try:
            for a in (json.loads(raw_o) or []):
                key = (a.get("api_key") or "").strip()
                if key:
                    oai.append({"name": (a.get("name") or "").strip() or "OpenAI",
                                "api_key": key, "org_id": (a.get("org_id") or "").strip()})
        except Exception:
            oai = []
    if not oai and (d.get("openai_api_key") or "").strip():
        _org = (d.get("openai_org_id") or "").strip()
        # Use a clean default name; the raw org/key label isn't a friendly team name.
        _nm = _org if (_org and not _org.lower().startswith(("key_", "sk-", "org-"))) else "OpenAI"
        oai = [{"name": _nm, "api_key": d["openai_api_key"].strip(), "org_id": _org}]
    d["openai_accounts"] = oai

    # Normalize ChatGPT teams into a list [{name, monthly, seats, members}]. Back-compat:
    # the legacy single monthly/seats/members trio becomes one team named "ChatGPT".
    teams = []
    raw_t = (d.get("openai_chatgpt_teams") or "").strip()
    if raw_t:
        try:
            teams = [t for t in (json.loads(raw_t) or []) if (t.get("name") or "").strip()]
        except Exception:
            teams = []
    if not teams:
        try:
            _legacy_monthly = float(d.get("openai_chatgpt_monthly") or 0)
        except (TypeError, ValueError):
            _legacy_monthly = 0.0
        if _legacy_monthly > 0:
            _legacy_members = []
            try:
                _lm = d.get("openai_chatgpt_members")
                if _lm:
                    _legacy_members = json.loads(_lm) if isinstance(_lm, str) else _lm
            except Exception:
                _legacy_members = []
            teams = [{"name": "ChatGPT", "monthly": _legacy_monthly,
                      "seats": int(d.get("openai_chatgpt_seats") or 0), "members": _legacy_members}]
    d["openai_chatgpt_teams"] = teams
    return d


def update_integration_settings(settings, tenant_id=1):
    conn = get_db()
    conn.execute(_insert_ignore_single_col_sql("integration_settings", "tenant_id"), (tenant_id,))
    allowed = [
        "jira_url", "jira_email", "jira_token", "jira_project", "jira_issue_type", "jira_enabled",
        "jira_admin_token", "jira_admin_org_id",
        "jira_mode", "jira_server_user", "jira_server_password",
        "bitbucket_workspace", "bitbucket_repo", "bitbucket_token", "bitbucket_enabled",
        "cursor_api_key", "cursor_enabled", "cursor_monthly_cost", "cursor_accounts",
        "openai_api_key", "openai_org_id", "openai_enabled", "openai_accounts",
        "openai_chatgpt_monthly", "openai_chatgpt_seats", "openai_chatgpt_members", "openai_chatgpt_teams",
        "twilio_api_key", "twilio_enabled", "twilio_monthly_cost",
        "sendgrid_api_key", "sendgrid_enabled", "sendgrid_monthly_cost",
    ]
    fields, params = [], []
    for key in allowed:
        if key in settings:
            val = settings[key]
            if key.endswith("_enabled"):
                val = 1 if val else 0
            elif key == "cursor_accounts" and not isinstance(val, str):
                # Store the accounts list as JSON (keep only name + api_key).
                val = json.dumps([{"name": (a.get("name") or "").strip(),
                                   "api_key": (a.get("api_key") or "").strip()}
                                  for a in (val or []) if (a.get("api_key") or "").strip()])
            elif key == "openai_chatgpt_members" and not isinstance(val, str):
                # ChatGPT Business/Team seat members (name + email) as JSON.
                val = json.dumps([{"name": (m.get("name") or "").strip(),
                                   "email": (m.get("email") or "").strip()}
                                  for m in (val or []) if ((m.get("name") or "").strip() or (m.get("email") or "").strip())])
            elif key == "openai_chatgpt_teams" and not isinstance(val, str):
                # Multiple ChatGPT workspaces/teams: name + monthly + seats + members.
                val = json.dumps([{
                    "name": (t.get("name") or "").strip(),
                    "monthly": float(t.get("monthly") or 0),
                    "seats": int(t.get("seats") or 0),
                    "members": [{"name": (m.get("name") or "").strip(), "email": (m.get("email") or "").strip()}
                                for m in (t.get("members") or []) if ((m.get("name") or "").strip() or (m.get("email") or "").strip())],
                } for t in (val or []) if (t.get("name") or "").strip()])
            elif key == "openai_accounts" and not isinstance(val, str):
                # Multiple OpenAI accounts/teams (name + api_key + org_id) as JSON.
                val = json.dumps([{"name": (a.get("name") or "").strip(),
                                   "api_key": (a.get("api_key") or "").strip(),
                                   "org_id": (a.get("org_id") or "").strip()}
                                  for a in (val or []) if (a.get("api_key") or "").strip()])
            fields.append(f"{key}=?")
            params.append(val)
    if not fields:
        conn.commit()
        conn.close()
        return
    fields.append("updated_at=CURRENT_TIMESTAMP")
    params.append(tenant_id)
    conn.execute(f"UPDATE integration_settings SET {', '.join(fields)} WHERE tenant_id=?", params)
    conn.commit()
    conn.close()


def log_email(recipients, subject, status="sent", error=None, report_type="scheduled", tenant_id=1):
    conn = get_db()
    conn.execute(
        "INSERT INTO email_log (recipients, subject, status, error, report_type, tenant_id) VALUES (?,?,?,?,?,?)",
        (recipients, subject, status, error, report_type, tenant_id)
    )
    conn.commit()
    conn.close()


def get_email_log(limit=20, tenant_id=1):
    conn = get_db()
    rows = conn.execute("SELECT * FROM email_log WHERE tenant_id=? ORDER BY id DESC LIMIT ?", (tenant_id, limit)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def save_filter(name, filters, tenant_id=1):
    conn = get_db()
    conn.execute(
        "INSERT INTO saved_filters (name, filters, tenant_id) VALUES (?, ?, ?)",
        (name, json.dumps(filters), tenant_id)
    )
    conn.commit()
    fid = conn.execute(_last_insert_id_sql()).fetchone()[0]
    conn.close()
    return fid


def get_saved_filters(tenant_id=None):
    conn = get_db()
    if tenant_id is not None:
        rows = conn.execute(
            "SELECT * FROM saved_filters WHERE tenant_id=? ORDER BY updated_at DESC",
            (tenant_id,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM saved_filters ORDER BY updated_at DESC").fetchall()
    conn.close()
    result = []
    for r in rows:
        result.append({
            "id": r["id"],
            "name": r["name"],
            "filters": json.loads(r["filters"]),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        })
    return result


def update_saved_filter(fid, name=None, filters=None, tenant_id=None):
    conn = get_db()
    where = " WHERE id=?"
    where_params = [fid]
    if tenant_id is not None:
        where += " AND tenant_id=?"
        where_params.append(tenant_id)
    if name and filters:
        conn.execute(
            "UPDATE saved_filters SET name=?, filters=?, updated_at=CURRENT_TIMESTAMP" + where,
            [name, json.dumps(filters)] + where_params
        )
    elif name:
        conn.execute("UPDATE saved_filters SET name=?, updated_at=CURRENT_TIMESTAMP" + where, [name] + where_params)
    elif filters:
        conn.execute("UPDATE saved_filters SET filters=?, updated_at=CURRENT_TIMESTAMP" + where, [json.dumps(filters)] + where_params)
    conn.commit()
    conn.close()


def delete_saved_filter(fid, tenant_id=None):
    conn = get_db()
    if tenant_id is not None:
        conn.execute("DELETE FROM saved_filters WHERE id=? AND tenant_id=?", (fid, tenant_id))
    else:
        conn.execute("DELETE FROM saved_filters WHERE id=?", (fid,))
    conn.commit()
    conn.close()


def get_sync_history(tenant_id=None):
    conn = get_db()
    if tenant_id is not None:
        # Tenant sees only their own syncs (NULL = global/system runs are hidden).
        # 'abandoned' rows are deploy/restart noise (a sync killed mid-run) — hide
        # them from the client view to avoid alarming "Process killed" entries.
        # Super admin (tenant_id is None) still sees them for debugging.
        rows = conn.execute(
            "SELECT * FROM sync_log WHERE tenant_id = ? AND status != 'abandoned' ORDER BY id DESC LIMIT 20",
            (tenant_id,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM sync_log ORDER BY id DESC LIMIT 20").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_monthly_summary(subscription_id=None, tenant_id=None, cloud_provider=None, reporting_currency=None):
    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency)
    query = f"""
        SELECT
            {_month_group_expr()} as month,
            SUM({_cost}) as total_cost,
            COUNT(*) as record_count,
            COUNT(DISTINCT resource_group) as rg_count,
            COUNT(DISTINCT service_name) as service_count,
            MAX(currency) as currency
        FROM cost_data
    """
    params = []
    conditions = []
    if subscription_id:
        conditions.append("subscription_id = ?")
        params.append(subscription_id)
    if tenant_id is not None:
        conditions.append("tenant_id = ?")
        params.append(tenant_id)
    if cloud_provider is not None:
        conditions.append("cloud_provider = ?")
        params.append(cloud_provider)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += f" GROUP BY {_month_group_expr()} ORDER BY month ASC"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_monthly_service_breakdown(subscription_id=None, tenant_id=None, cloud_provider=None, reporting_currency=None):
    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency)
    query = f"""
        SELECT
            {_month_group_expr()} as month,
            service_name,
            SUM({_cost}) as total_cost,
            MAX(currency) as currency
        FROM cost_data
    """
    params = []
    conditions = []
    if subscription_id:
        conditions.append("subscription_id = ?")
        params.append(subscription_id)
    if tenant_id is not None:
        conditions.append("tenant_id = ?")
        params.append(tenant_id)
    if cloud_provider is not None:
        conditions.append("cloud_provider = ?")
        params.append(cloud_provider)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += f" GROUP BY {_month_group_expr()}, service_name ORDER BY month ASC, total_cost DESC"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_monthly_rg_breakdown(subscription_id=None, tenant_id=None, cloud_provider=None, reporting_currency=None):
    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency)
    query = f"""
        SELECT
            {_month_group_expr()} as month,
            resource_group,
            SUM({_cost}) as total_cost,
            MAX(currency) as currency
        FROM cost_data
    """
    params = []
    conditions = []
    if subscription_id:
        conditions.append("subscription_id = ?")
        params.append(subscription_id)
    if tenant_id is not None:
        conditions.append("tenant_id = ?")
        params.append(tenant_id)
    if cloud_provider is not None:
        conditions.append("cloud_provider = ?")
        params.append(cloud_provider)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += f" GROUP BY {_month_group_expr()}, resource_group ORDER BY month ASC, total_cost DESC"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_monthly_subscription_breakdown(subscription_id=None, tenant_id=None, cloud_provider=None, reporting_currency=None):
    """Per month, per subscription totals (with display name from subscriptions and cloud_providers tables)."""
    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency, col="cd.cost", cur_col="cd.currency")
    query = f"""
        SELECT
            {_month_group_expr('cd.date')} as month,
            cd.subscription_id,
            cd.cloud_provider,
            s.name as subscription_name,
            cp.name as provider_name,
            SUM({_cost}) as total_cost
        FROM cost_data cd
        LEFT JOIN subscriptions s ON s.subscription_id = cd.subscription_id
        LEFT JOIN cloud_providers cp ON cp.provider_id = cd.subscription_id
    """
    params = []
    conditions = []
    if subscription_id:
        conditions.append("cd.subscription_id = ?")
        params.append(subscription_id)
    if tenant_id is not None:
        conditions.append("cd.tenant_id = ?")
        params.append(tenant_id)
    if cloud_provider is not None:
        conditions.append("cd.cloud_provider = ?")
        params.append(cloud_provider)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += f"""
        GROUP BY {_month_group_expr('cd.date')}, cd.subscription_id, s.name, cp.name, cd.cloud_provider
        ORDER BY month ASC, total_cost DESC
    """
    rows = conn.execute(query, params).fetchall()
    conn.close()

    result = []
    for r in rows:
        raw_id = r["subscription_id"] or ""
        cloud = r["cloud_provider"] or "azure"
        if r["subscription_name"]:
            name = r["subscription_name"]
        elif r["provider_name"]:
            name = r["provider_name"]
        elif raw_id and raw_id.isdigit() and len(raw_id) > 6:
            label = "Project" if cloud == "gcp" else "Account"
            name = f"{label} ···{raw_id[-4:]}"
        else:
            name = raw_id[:24] or "Unknown"
        result.append({
            "month": r["month"],
            "subscription_id": raw_id,
            "subscription_name": name,
            "cloud_provider": cloud,
            "total_cost": round(r["total_cost"] or 0, 2),
        })
    return result


def get_stats(subscription_id=None, tenant_id=None, reporting_currency=None):
    conn = get_db()
    stats = {}
    where = []
    params = []
    if subscription_id:
        where.append("subscription_id = ?")
        params.append(subscription_id)
    if tenant_id is not None:
        where.append("tenant_id = ?")
        params.append(tenant_id)
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    _cost = _converted_cost_sql(reporting_currency)
    row = conn.execute(
        f"SELECT COUNT(*) as cnt, SUM({_cost}) as total, MIN(date) as min_date, MAX(date) as max_date FROM cost_data {clause}",
        params
    ).fetchone()
    stats["total_records"] = row["cnt"]
    stats["total_cost"] = round(row["total"] or 0, 2)
    stats["date_range_from"] = row["min_date"]
    stats["date_range_to"] = row["max_date"]
    conn.close()
    return stats


def insert_activity_logs(logs, subscription_id=None, cloud_provider="azure", tenant_id=1):
    if not logs:
        return 0
    conn = get_db()
    cursor = conn.cursor()
    inserted = 0
    sub = subscription_id or ""
    cp = cloud_provider or "azure"
    tid = tenant_id or 1
    for log in logs:
        try:
            t = list(log)
            eid = (t[0] or "").strip()
            if not eid:
                h = hashlib.sha256(
                    "|".join(
                        str(x) for x in (sub, cp, t[1], t[2], t[3], t[8], t[4])
                    ).encode("utf-8", errors="replace")
                ).hexdigest()[:48]
                eid = f"synth:{h}"
            _insert_kw = "INSERT" if DB_ENGINE == "postgres" else "INSERT OR IGNORE"
            _conflict_sql = "ON CONFLICT (event_id) DO NOTHING" if DB_ENGINE == "postgres" else ""
            cursor.execute(f"""
                {_insert_kw} INTO activity_logs
                (event_id, subscription_id, cloud_provider, timestamp, caller, operation, operation_name,
                 resource_group, resource_type, resource_name, resource_id,
                 status, level, category, description, tenant_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                {_conflict_sql}
            """, (eid, sub, cp, *t[1:], tid))
            inserted += cursor.rowcount
        except Exception:
            pass
    conn.commit()
    conn.close()
    return inserted


def query_activity_logs(filters=None):
    conn = get_db()
    # Join subscriptions so API/UI get subscription_name (activity_logs only stores subscription_id)
    query = """
        SELECT al.id, al.event_id, al.subscription_id, al.timestamp, al.caller, al.operation,
               al.operation_name, al.resource_group, al.resource_type, al.resource_name,
               al.resource_id, al.status, al.level, al.category, al.description, al.created_at,
               COALESCE(s.name, al.subscription_id, '') AS subscription_name
        FROM activity_logs al
        LEFT JOIN subscriptions s ON s.subscription_id = al.subscription_id
        WHERE 1=1
    """
    params = []

    if filters:
        if filters.get("tenant_id") is not None:
            query += " AND al.tenant_id = ?"
            params.append(filters["tenant_id"])
        if filters.get("subscription_id"):
            query += " AND al.subscription_id = ?"
            params.append(filters["subscription_id"])
        if filters.get("date_from"):
            query += " AND al.timestamp >= ?"
            params.append(filters["date_from"])
        if filters.get("date_to"):
            query += " AND al.timestamp <= ?"
            params.append(filters["date_to"] + "T23:59:59")
        if filters.get("caller"):
            query += " AND al.caller LIKE ?"
            params.append(f"%{filters['caller']}%")
        if filters.get("resource_group"):
            query += " AND al.resource_group LIKE ?"
            params.append(f"%{filters['resource_group']}%")
        if filters.get("status"):
            query += " AND al.status = ?"
            params.append(filters["status"])
        if filters.get("level"):
            query += " AND al.level = ?"
            params.append(filters["level"])
        if filters.get("cloud_provider"):
            query += " AND al.cloud_provider = ?"
            params.append(filters["cloud_provider"])
        if filters.get("search"):
            query += """ AND (al.caller LIKE ? OR al.operation_name LIKE ?
                         OR al.resource_name LIKE ? OR al.resource_group LIKE ?
                         OR al.description LIKE ?)"""
            s = f"%{filters['search']}%"
            params.extend([s, s, s, s, s])

    query += " ORDER BY al.timestamp DESC"
    limit = filters.get("limit", 200) if filters else 200
    query += " LIMIT ?"
    params.append(limit)

    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_activity_stats(tenant_id=None):
    conn = get_db()
    stats = {}
    where = " WHERE tenant_id = ?" if tenant_id is not None else ""
    params = [tenant_id] if tenant_id is not None else []

    row = conn.execute(f"SELECT COUNT(*) as cnt, MIN(timestamp) as min_ts, MAX(timestamp) as max_ts FROM activity_logs{where}", params).fetchone()
    stats["total_events"] = row["cnt"]
    stats["earliest"] = row["min_ts"]
    stats["latest"] = row["max_ts"]

    caller_where = where + (" AND" if where else " WHERE") + " caller IS NOT NULL AND caller != ''"
    callers = conn.execute(f"SELECT DISTINCT caller FROM activity_logs{caller_where} ORDER BY caller", params).fetchall()
    stats["callers"] = [r[0] for r in callers]

    statuses = conn.execute(f"SELECT status, COUNT(*) as cnt FROM activity_logs{where} GROUP BY status ORDER BY cnt DESC", params).fetchall()
    stats["by_status"] = {r["status"]: r["cnt"] for r in statuses}

    recent = conn.execute(f"""
        SELECT caller, operation_name, resource_name, resource_group, status, level, timestamp
        FROM activity_logs{where} ORDER BY timestamp DESC LIMIT 10
    """, params).fetchall()
    stats["recent"] = [dict(r) for r in recent]

    return stats


def get_latest_activity_timestamp(subscription_id=None):
    conn = get_db()
    if subscription_id:
        row = conn.execute("SELECT MAX(timestamp) as max_ts FROM activity_logs WHERE subscription_id = ?",
                           (subscription_id,)).fetchone()
    else:
        row = conn.execute("SELECT MAX(timestamp) as max_ts FROM activity_logs").fetchone()
    conn.close()
    return row["max_ts"] if row and row["max_ts"] else None


def save_caller_names(name_map):
    if not name_map:
        return
    conn = get_db()
    for cid, name in name_map.items():
        conn.execute(
            _insert_replace_sql("caller_names", ["caller_id", "display_name", "updated_at"], "caller_id"),
            (cid, name, datetime.utcnow().isoformat())
        )
    conn.commit()
    conn.close()


def get_caller_names():
    conn = get_db()
    rows = conn.execute("SELECT caller_id, display_name FROM caller_names").fetchall()
    conn.close()
    return {r["caller_id"]: r["display_name"] for r in rows}


def save_aws_resource_names(name_map: dict, provider_id: str = None):
    """Cache AWS resource ID → display name (e.g. EC2 instance Name tag)."""
    if not name_map:
        return
    conn = get_db()
    now = datetime.utcnow().isoformat()
    for resource_id, display_name in name_map.items():
        conn.execute(
            _insert_replace_sql("aws_resource_names", ["resource_id", "display_name", "provider_id", "updated_at"], "resource_id"),
            (resource_id, display_name, provider_id, now)
        )
    conn.commit()
    conn.close()


def get_aws_resource_names() -> dict:
    """Return all cached AWS resource ID → display name mappings."""
    conn = get_db()
    rows = conn.execute("SELECT resource_id, display_name FROM aws_resource_names").fetchall()
    conn.close()
    return {r["resource_id"]: r["display_name"] for r in rows}

def upsert_resource_configs(configs):
    """Insert or update resource configuration from ARG."""
    conn = get_db()
    args = []
    for c in configs:
        args.append((
            c.get("subscription_id"),
            c.get("resource_group"),
            c.get("resource_type"),
            c.get("resource_name"),
            c.get("location"),
            c.get("sku_name"),
            json.dumps(c.get("config_json", {})),
            c.get("power_state") or "",
            datetime.utcnow().isoformat()
        ))
    if not args:
        conn.close()
        return 0

    conn.executemany("""
        INSERT INTO resource_configs
        (subscription_id, resource_group, resource_type, resource_name, location, sku_name, config_json, power_state, last_synced)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(subscription_id, resource_group, resource_name)
        DO UPDATE SET
            resource_type=excluded.resource_type,
            location=excluded.location,
            sku_name=excluded.sku_name,
            config_json=excluded.config_json,
            power_state=excluded.power_state,
            last_synced=excluded.last_synced
    """, args)
    conn.commit()
    count = conn.total_changes
    conn.close()
    return count

def get_resource_config(subscription_id, resource_group, resource_name, tenant_id=None):
    conn = get_db()
    query = """
        SELECT rc.* FROM resource_configs rc
        LEFT JOIN subscriptions s ON s.subscription_id = rc.subscription_id
        WHERE rc.subscription_id = ? AND rc.resource_group = ? AND rc.resource_name = ?
    """
    params = [subscription_id, resource_group, resource_name]
    if tenant_id is not None:
        query += " AND COALESCE(s.tenant_id, 1) = ?"
        params.append(tenant_id)
    row = conn.execute(query, params).fetchone()
    conn.close()
    if row:
        d = dict(row)
        d["config_json"] = json.loads(d["config_json"]) if d["config_json"] else {}
        return d
    return None

def get_all_resource_configs(
    subscription_id=None,
    resource_group=None,
    resource_type=None,
    search=None,
    limit=500,
    tenant_id=None,
):
    conn = get_db()
    query = """
        SELECT rc.*, COALESCE(s.name, rc.subscription_id, '') AS subscription_name
        FROM resource_configs rc
        LEFT JOIN subscriptions s ON s.subscription_id = rc.subscription_id
        WHERE 1=1
    """
    params = []
    if tenant_id is not None:
        query += " AND COALESCE(s.tenant_id, 1) = ?"
        params.append(tenant_id)
    if subscription_id:
        query += " AND rc.subscription_id = ?"
        params.append(subscription_id)
    if resource_group:
        query += " AND rc.resource_group = ?"
        params.append(resource_group)
    if resource_type:
        query += " AND rc.resource_type = ?"
        params.append(resource_type)
    if search:
        query += """ AND (
            rc.resource_group LIKE ? OR rc.resource_name LIKE ? OR rc.resource_type LIKE ?
            OR IFNULL(rc.sku_name,'') LIKE ? OR IFNULL(s.name,'') LIKE ?
        )"""
        s = f"%{search}%"
        params.extend([s, s, s, s, s])

    query += " ORDER BY rc.resource_name ASC LIMIT ?"
    params.append(min(max(1, int(limit)), 2000))

    rows = conn.execute(query, params).fetchall()
    conn.close()

    results = []
    for r in rows:
        d = dict(r)
        d["config_json"] = json.loads(d["config_json"]) if d["config_json"] else {}
        results.append(d)
    return results


def get_resource_config_filter_options(tenant_id=None):
    """Distinct subscriptions, resource groups and resource types across all configs."""
    conn = get_db()
    tenant_clause = ""
    tenant_params = []
    if tenant_id is not None:
        tenant_clause = " AND COALESCE(s.tenant_id, 1) = ?"
        tenant_params = [tenant_id]
    subs = conn.execute(f"""
        SELECT DISTINCT rc.subscription_id AS v, COALESCE(s.name, rc.subscription_id, '') AS label
        FROM resource_configs rc
        LEFT JOIN subscriptions s ON s.subscription_id = rc.subscription_id
        WHERE rc.subscription_id IS NOT NULL AND trim(rc.subscription_id) != ''{tenant_clause}
        ORDER BY label
    """, tenant_params).fetchall()
    rgs = conn.execute(f"""
        SELECT DISTINCT rc.resource_group AS v
        FROM resource_configs rc
        LEFT JOIN subscriptions s ON s.subscription_id = rc.subscription_id
        WHERE rc.resource_group IS NOT NULL AND trim(rc.resource_group) != ''{tenant_clause}
        ORDER BY rc.resource_group
    """, tenant_params).fetchall()
    types = conn.execute(f"""
        SELECT DISTINCT rc.resource_type AS v
        FROM resource_configs rc
        LEFT JOIN subscriptions s ON s.subscription_id = rc.subscription_id
        WHERE rc.resource_type IS NOT NULL AND trim(rc.resource_type) != ''{tenant_clause}
        ORDER BY rc.resource_type
    """, tenant_params).fetchall()
    conn.close()
    return {
        "subscriptions": [{"id": r["v"], "name": r["label"]} for r in subs if r["v"]],
        "resource_groups": [r["v"] for r in rgs if r["v"]],
        "resource_types": [r["v"] for r in types if r["v"]],
    }


def get_activity_distinct(column, tenant_id=None):
    conn = get_db()
    valid = ["caller", "resource_group", "status", "level", "operation_name"]
    if column not in valid:
        return []
    where = f"WHERE {column} IS NOT NULL AND {column} != ''"
    params = []
    if tenant_id is not None:
        where += " AND tenant_id = ?"
        params.append(tenant_id)
    rows = conn.execute(f"SELECT DISTINCT {column} FROM activity_logs {where} ORDER BY {column}", params).fetchall()
    conn.close()
    return [r[0] for r in rows]


# ─── Cloud Providers ──────────────────────────────────────────────────────────

def get_cloud_providers(enabled_only=False, tenant_id=None):
    conn = get_db()
    params = []
    conditions = []
    if enabled_only:
        conditions.append("enabled=1")
    if tenant_id is not None:
        conditions.append("tenant_id=?")
        params.append(tenant_id)
    q = "SELECT id,provider_type,name,provider_id,enabled,last_sync,sync_error,created_at,tenant_id FROM cloud_providers"
    if conditions:
        q += " WHERE " + " AND ".join(conditions)
    q += " ORDER BY provider_type, name"
    rows = conn.execute(q, params).fetchall()

    # Latest ingested data date per provider so the UI can flag connections whose
    # sync "succeeds" but whose source has stopped producing rows (e.g. a tenant's
    # GCP billing export silently breaking). AWS accounts map 1:1 to
    # subscription_id; GCP/Azure connections can cover many projects/subs, so
    # those fall back to the provider-type-wide latest for the tenant.
    acct_latest = {(r["cloud_provider"], r["tenant_id"], r["subscription_id"]): r["mx"] for r in conn.execute(
        "SELECT cloud_provider, tenant_id, subscription_id, MAX(substr(date,1,10)) AS mx "
        "FROM cost_data GROUP BY cloud_provider, tenant_id, subscription_id")}
    type_latest = {(r["cloud_provider"], r["tenant_id"]): r["mx"] for r in conn.execute(
        "SELECT cloud_provider, tenant_id, MAX(substr(date,1,10)) AS mx "
        "FROM cost_data GROUP BY cloud_provider, tenant_id")}
    conn.close()

    out = []
    for r in rows:
        d = dict(r)
        latest = acct_latest.get((d["provider_type"], d["tenant_id"], d["provider_id"])) \
                 or type_latest.get((d["provider_type"], d["tenant_id"]))
        d["latest_data_date"] = latest
        stale = False
        if latest and d.get("enabled"):
            try:
                lag = (datetime.utcnow() - datetime.strptime(latest, "%Y-%m-%d")).days
                # Billing exports lag 1-3 days normally; beyond that the source
                # has likely stopped producing data even if syncs report success.
                stale = lag > (4 if d["provider_type"] == "gcp" else 3)
            except Exception:
                pass
        d["data_stale"] = stale
        out.append(d)
    return out


def get_cloud_provider(provider_id_pk, tenant_id=None):
    conn = get_db()
    if tenant_id is not None:
        # Tenant-scoped: only return the provider if it belongs to this tenant
        row = conn.execute(
            "SELECT * FROM cloud_providers WHERE id=? AND tenant_id=?",
            (provider_id_pk, tenant_id),
        ).fetchone()
    else:
        # No tenant scope (super admin) — return regardless of owner
        row = conn.execute("SELECT * FROM cloud_providers WHERE id=?", (provider_id_pk,)).fetchone()
    conn.close()
    if row:
        d = dict(row)
        try:
            d["credentials_json"] = json.loads(d["credentials_json"])
        except Exception:
            d["credentials_json"] = {}
        return d
    return None


def upsert_cloud_provider(provider_type, name, provider_id, credentials, enabled=True, tenant_id=None):
    conn = get_db()
    creds_str = json.dumps(credentials) if isinstance(credentials, dict) else credentials
    if tenant_id is not None:
        existing = conn.execute(
            "SELECT id FROM cloud_providers WHERE provider_type=? AND provider_id=? AND tenant_id=?",
            (provider_type, provider_id, tenant_id)
        ).fetchone()
    else:
        existing = conn.execute(
            "SELECT id FROM cloud_providers WHERE provider_type=? AND provider_id=?",
            (provider_type, provider_id)
        ).fetchone()
    if existing:
        conn.execute("""
            UPDATE cloud_providers SET name=?,credentials_json=?,enabled=?
            WHERE provider_type=? AND provider_id=?
        """, (name, creds_str, 1 if enabled else 0, provider_type, provider_id))
        row_id = existing["id"]
    else:
        if tenant_id is not None:
            cur = conn.execute("""
                INSERT INTO cloud_providers(provider_type,name,provider_id,credentials_json,enabled,tenant_id)
                VALUES(?,?,?,?,?,?)
            """, (provider_type, name, provider_id, creds_str, 1 if enabled else 0, tenant_id))
        else:
            cur = conn.execute("""
                INSERT INTO cloud_providers(provider_type,name,provider_id,credentials_json,enabled)
                VALUES(?,?,?,?,?)
            """, (provider_type, name, provider_id, creds_str, 1 if enabled else 0))
        row_id = cur.lastrowid
    conn.commit()
    conn.close()
    return row_id


def toggle_cloud_provider(pk, enabled, tenant_id=None):
    conn = get_db()
    if tenant_id is not None:
        cur = conn.execute("UPDATE cloud_providers SET enabled=? WHERE id=? AND tenant_id=?",
                           (1 if enabled else 0, pk, tenant_id))
    else:
        cur = conn.execute("UPDATE cloud_providers SET enabled=? WHERE id=?", (1 if enabled else 0, pk))
    conn.commit()
    affected = cur.rowcount
    conn.close()
    return affected


def delete_cloud_provider(pk, tenant_id=None):
    conn = get_db()
    if tenant_id is not None:
        cur = conn.execute("DELETE FROM cloud_providers WHERE id=? AND tenant_id=?", (pk, tenant_id))
    else:
        cur = conn.execute("DELETE FROM cloud_providers WHERE id=?", (pk,))
    conn.commit()
    affected = cur.rowcount
    conn.close()
    return affected


def update_cloud_provider_sync_time(pk, error=None):
    conn = get_db()
    conn.execute("UPDATE cloud_providers SET last_sync=?, sync_error=? WHERE id=?",
                 (datetime.utcnow().isoformat(), error, pk))
    conn.commit()
    conn.close()


# ─── Budgets ──────────────────────────────────────────────────────────────────

def get_budgets(enabled_only=False, tenant_id=None):
    conn = get_db()
    params = []
    conditions = []
    if enabled_only:
        conditions.append("enabled=1")
    if tenant_id is not None:
        conditions.append("tenant_id=?")
        params.append(tenant_id)
    q = "SELECT * FROM budgets"
    if conditions:
        q += " WHERE " + " AND ".join(conditions)
    q += " ORDER BY name"
    rows = conn.execute(q, params).fetchall()
    conn.close()
    result = []
    for r in rows:
        d = dict(r)
        d["alert_thresholds"] = json.loads(d["alert_thresholds"]) if d["alert_thresholds"] else [80, 100]
        d["alert_channels"] = json.loads(d["alert_channels"]) if d["alert_channels"] else ["email"]
        result.append(d)
    return result


def create_budget(name, amount, provider_type="all", provider_id="",
                  period="monthly", alert_thresholds=None, alert_channels=None,
                  tenant_id=None, resource_group="", service_name="", scope_label="",
                  alert_emails="", start_date="", end_date=""):
    if alert_thresholds is None:
        alert_thresholds = [80, 100]
    if alert_channels is None:
        alert_channels = ["email"]
    conn = get_db()
    if tenant_id is not None:
        cur = conn.execute("""
            INSERT INTO budgets(name,provider_type,provider_id,amount,period,
                                alert_thresholds,alert_channels,tenant_id,
                                resource_group,service_name,scope_label,alert_emails,start_date,end_date)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (name, provider_type, provider_id, amount, period,
              json.dumps(alert_thresholds), json.dumps(alert_channels), tenant_id,
              resource_group, service_name, scope_label, alert_emails, start_date, end_date))
    else:
        cur = conn.execute("""
            INSERT INTO budgets(name,provider_type,provider_id,amount,period,
                                alert_thresholds,alert_channels,
                                resource_group,service_name,scope_label,alert_emails,start_date,end_date)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (name, provider_type, provider_id, amount, period,
              json.dumps(alert_thresholds), json.dumps(alert_channels),
              resource_group, service_name, scope_label, alert_emails, start_date, end_date))
    budget_id = cur.lastrowid
    conn.commit()
    conn.close()
    return budget_id


def update_budget(budget_id, **kwargs):
    conn = get_db()
    fields = []
    params = []
    for k, v in kwargs.items():
        if k in ("name", "amount", "provider_type", "provider_id", "period", "enabled",
                 "resource_group", "service_name", "scope_label", "alert_emails",
                 "start_date", "end_date"):
            fields.append(f"{k}=?")
            params.append(v)
        elif k in ("alert_thresholds", "alert_channels"):
            fields.append(f"{k}=?")
            params.append(json.dumps(v) if isinstance(v, list) else v)
    if not fields:
        conn.close()
        return
    fields.append("updated_at=?")
    params.append(datetime.utcnow().isoformat())
    params.append(budget_id)
    conn.execute(f"UPDATE budgets SET {', '.join(fields)} WHERE id=?", params)
    conn.commit()
    conn.close()


def delete_budget(budget_id):
    conn = get_db()
    conn.execute("DELETE FROM budget_alerts WHERE budget_id=?", (budget_id,))
    conn.execute("DELETE FROM budgets WHERE id=?", (budget_id,))
    conn.commit()
    conn.close()


# ─── Budget Alerts ────────────────────────────────────────────────────────────

def log_budget_alert(budget_id, threshold_pct, current_spend, budget_amount, notified_via=None):
    conn = get_db()
    conn.execute("""
        INSERT INTO budget_alerts(budget_id,threshold_pct,current_spend,budget_amount,notified_via)
        VALUES(?,?,?,?,?)
    """, (budget_id, threshold_pct, current_spend, budget_amount,
          json.dumps(notified_via or [])))
    conn.commit()
    conn.close()


def get_budget_alerts(budget_id=None, limit=50, tenant_id=None):
    conn = get_db()
    if budget_id:
        if tenant_id is not None:
            rows = conn.execute("""
                SELECT ba.*, b.name AS budget_name FROM budget_alerts ba
                JOIN budgets b ON b.id=ba.budget_id
                WHERE ba.budget_id=? AND b.tenant_id=? ORDER BY ba.triggered_at DESC LIMIT ?
            """, (budget_id, tenant_id, limit)).fetchall()
        else:
            rows = conn.execute("""
                SELECT ba.*, b.name AS budget_name FROM budget_alerts ba
                JOIN budgets b ON b.id=ba.budget_id
                WHERE ba.budget_id=? ORDER BY ba.triggered_at DESC LIMIT ?
            """, (budget_id, limit)).fetchall()
    else:
        if tenant_id is not None:
            rows = conn.execute("""
                SELECT ba.*, b.name AS budget_name FROM budget_alerts ba
                JOIN budgets b ON b.id=ba.budget_id
                WHERE b.tenant_id=? ORDER BY ba.triggered_at DESC LIMIT ?
            """, (tenant_id, limit)).fetchall()
        else:
            rows = conn.execute("""
                SELECT ba.*, b.name AS budget_name FROM budget_alerts ba
                JOIN budgets b ON b.id=ba.budget_id
                ORDER BY ba.triggered_at DESC LIMIT ?
            """, (limit,)).fetchall()
    conn.close()
    result = []
    for r in rows:
        d = dict(r)
        d["notified_via"] = json.loads(d["notified_via"]) if d["notified_via"] else []
        result.append(d)
    return result


def get_recent_budget_alert(budget_id, threshold_pct, within_hours=24):
    """Return True if an alert for this budget+threshold already fired within the window."""
    conn = get_db()
    cutoff = (datetime.utcnow() - __import__("datetime").timedelta(hours=within_hours)).isoformat()
    row = conn.execute("""
        SELECT id FROM budget_alerts
        WHERE budget_id=? AND threshold_pct=? AND triggered_at>=?
        LIMIT 1
    """, (budget_id, threshold_pct, cutoff)).fetchone()
    conn.close()
    return row is not None


# ─── Data Freshness ───────────────────────────────────────────────────────────

def get_data_freshness(tenant_id=None):
    """Return last-sync time and latest data date per cloud_provider."""
    conn = get_db()
    if tenant_id is not None:
        rows = conn.execute("""
            SELECT cloud_provider,
                   MAX(date)       AS latest_date,
                   MAX(created_at) AS last_ingested,
                   COUNT(*)        AS record_count
            FROM cost_data
            WHERE tenant_id=?
            GROUP BY cloud_provider
        """, (tenant_id,)).fetchall()
    else:
        rows = conn.execute("""
            SELECT cloud_provider,
                   MAX(date)       AS latest_date,
                   MAX(created_at) AS last_ingested,
                   COUNT(*)        AS record_count
            FROM cost_data
            GROUP BY cloud_provider
        """).fetchall()
    conn.close()
    result = []
    now = datetime.utcnow()
    for r in rows:
        d = dict(r)
        # billing lag: cloud providers typically have 24-72 hr data lag
        lag_map = {"aws": 48, "gcp": 72, "azure": 24}
        expected_lag_hrs = lag_map.get(d["cloud_provider"], 24)
        if d["latest_date"]:
            from datetime import date as _date
            try:
                latest = datetime.strptime(d["latest_date"], "%Y-%m-%d")
                lag_days = (now - latest).days
                d["lag_days"] = lag_days
                d["expected_lag_hrs"] = expected_lag_hrs
                d["is_stale"] = lag_days > (expected_lag_hrs / 24 + 1)
            except Exception:
                d["lag_days"] = None
                d["is_stale"] = False
        result.append(d)
    return result


def get_cost_by_cloud(tenant_id=None, date_from=None, date_to=None, reporting_currency=None):
    """Total cost grouped by cloud_provider for the dashboard cloud breakdown card."""
    conn = get_db()
    conditions = ["1=1"]
    params = []
    if tenant_id is not None:
        conditions.append("tenant_id = ?")
        params.append(tenant_id)
    if date_from:
        conditions.append("date >= ?")
        params.append(date_from)
    if date_to:
        conditions.append("date <= ?")
        params.append(date_to)
    _cost = _converted_cost_sql(reporting_currency)
    query = f"""
        SELECT cloud_provider, SUM({_cost}) as total_cost, COUNT(*) as records
        FROM cost_data WHERE {' AND '.join(conditions)}
        GROUP BY cloud_provider ORDER BY total_cost DESC
    """
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_distinct_cloud_providers_in_data(tenant_id=None):
    """Return list of cloud providers that have cost data for this tenant."""
    conn = get_db()
    conditions = ["cloud_provider IS NOT NULL"]
    params = []
    if tenant_id is not None:
        conditions.append("tenant_id = ?")
        params.append(tenant_id)
    rows = conn.execute(
        f"SELECT DISTINCT cloud_provider FROM cost_data WHERE {' AND '.join(conditions)} ORDER BY cloud_provider",
        params
    ).fetchall()
    conn.close()
    return [r["cloud_provider"] for r in rows]


# ─── SaaS: Tenant management ──────────────────────────────────────────────────

def create_tenant(name: str, slug: str, owner_email: str, plan: str = "free") -> int:
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO tenants(name,slug,owner_email,plan) VALUES(?,?,?,?)",
        (name, slug.lower().replace(" ", "-"), owner_email, plan)
    )
    tenant_id = cur.lastrowid
    conn.commit()
    conn.close()
    return tenant_id


def get_tenant(tenant_id: int = None, slug: str = None) -> dict:
    conn = get_db()
    if slug:
        row = conn.execute("SELECT * FROM tenants WHERE slug=?", (slug,)).fetchone()
    else:
        row = conn.execute("SELECT * FROM tenants WHERE id=?", (tenant_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_all_tenants() -> list:
    from currency import tenant_reporting_currency, symbol as _cur_symbol
    conn = get_db()
    rows = conn.execute(f"""
        SELECT t.*,
               (SELECT COUNT(*) FROM users u WHERE u.tenant_id=t.id) AS user_count,
               (SELECT COUNT(*) FROM cloud_providers cp WHERE cp.tenant_id=t.id) AS provider_count,
               (SELECT COUNT(*) FROM cost_data cd WHERE cd.tenant_id=t.id) AS cost_rows,
               (SELECT COALESCE(SUM(cd.cost), 0) FROM cost_data cd
                  WHERE cd.tenant_id = t.id AND cd.date >= {_month_start_expr()}) AS cloud_spend_30d_raw,
               (SELECT COALESCE(SUM(cd.cost), 0) FROM cost_data cd
                  WHERE cd.tenant_id = t.id AND cd.date >= {_month_start_expr(1)}
                        AND cd.date < {_month_start_expr()}) AS cloud_spend_prev_30d_raw
        FROM tenants t ORDER BY t.created_at DESC
    """).fetchall()
    conn.close()
    result = []
    for r in rows:
        d = dict(r)
        rep = tenant_reporting_currency(d["id"], get_db)
        d["reporting_currency"] = rep
        d["currency_symbol"] = _cur_symbol(rep)
        # Convert raw USD spend to tenant's reporting currency
        from currency import convert, get_rates
        rates = get_rates()
        raw = float(d.get("cloud_spend_30d_raw") or 0)
        prev_raw = float(d.get("cloud_spend_prev_30d_raw") or 0)
        d["cloud_spend_30d"] = round(convert(raw, "USD", rep, rates), 2)
        d["cloud_spend_prev_30d"] = round(convert(prev_raw, "USD", rep, rates), 2)
        result.append(d)
    return result


def delete_tenant(tenant_id: int) -> None:
    conn = get_db()
    conn.execute("DELETE FROM cost_data WHERE tenant_id=?", (tenant_id,))
    conn.execute("DELETE FROM cloud_providers WHERE tenant_id=?", (tenant_id,))
    conn.execute("DELETE FROM users WHERE tenant_id=?", (tenant_id,))
    conn.execute("DELETE FROM email_settings WHERE tenant_id=?", (tenant_id,))
    conn.execute("DELETE FROM tenants WHERE id=?", (tenant_id,))
    conn.commit()
    conn.close()


def update_tenant(tenant_id: int, **kwargs):
    conn = get_db()
    allowed = {"name", "plan", "status", "max_users", "max_cloud_providers", "owner_email"}
    fields = [f"{k}=?" for k in kwargs if k in allowed]
    vals = [v for k, v in kwargs.items() if k in allowed]
    if fields:
        vals.append(datetime.utcnow().isoformat())
        vals.append(tenant_id)
        conn.execute(f"UPDATE tenants SET {','.join(fields)},updated_at=? WHERE id=?", vals)
        conn.commit()
    conn.close()


def slugify(name: str) -> str:
    import re
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    conn = get_db()
    base, n = slug, 1
    while conn.execute("SELECT 1 FROM tenants WHERE slug=?", (slug,)).fetchone():
        slug, n = f"{base}-{n}", n + 1
    conn.close()
    return slug


# ─── SaaS: User management ────────────────────────────────────────────────────

def create_user(tenant_id: int, email: str, password: str,
                full_name: str = "", role: str = "admin") -> int:
    from werkzeug.security import generate_password_hash
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO users(tenant_id,email,password_hash,full_name,role,invite_accepted) VALUES(?,?,?,?,?,1)",
        (tenant_id, email.lower(), generate_password_hash(password), full_name, role)
    )
    user_id = cur.lastrowid
    conn.commit()
    conn.close()
    return user_id


def get_user_by_email(email: str, tenant_id: int = None) -> dict:
    conn = get_db()
    if tenant_id:
        row = conn.execute(
            "SELECT u.*,t.name AS tenant_name,t.slug AS tenant_slug,t.plan,t.status AS tenant_status "
            "FROM users u JOIN tenants t ON t.id=u.tenant_id "
            "WHERE u.email=? AND u.tenant_id=?",
            (email.lower(), tenant_id)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT u.*,t.name AS tenant_name,t.slug AS tenant_slug,t.plan,t.status AS tenant_status "
            "FROM users u JOIN tenants t ON t.id=u.tenant_id WHERE u.email=?",
            (email.lower(),)
        ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_tenant_users(tenant_id: int) -> list:
    conn = get_db()
    rows = conn.execute(
        "SELECT id,email,full_name,role,last_login,invite_accepted,created_at "
        "FROM users WHERE tenant_id=? ORDER BY created_at",
        (tenant_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def update_user_last_login(user_id: int):
    conn = get_db()
    conn.execute("UPDATE users SET last_login=? WHERE id=?",
                 (datetime.utcnow().isoformat(), user_id))
    conn.commit()
    conn.close()


def update_user_role(user_id: int, tenant_id: int, role: str):
    conn = get_db()
    conn.execute("UPDATE users SET role=? WHERE id=? AND tenant_id=?",
                 (role, user_id, tenant_id))
    conn.commit()
    conn.close()


def delete_user(user_id: int, tenant_id: int):
    conn = get_db()
    conn.execute("DELETE FROM users WHERE id=? AND tenant_id=?", (user_id, tenant_id))
    conn.commit()
    conn.close()


def create_invite(tenant_id: int, email: str, role: str = "viewer") -> str:
    token = secrets.token_urlsafe(32)
    conn = get_db()
    existing = conn.execute(
        "SELECT id FROM users WHERE tenant_id=? AND email=?",
        (tenant_id, email.lower())
    ).fetchone()
    if existing:
        conn.execute("UPDATE users SET invite_token=?,role=? WHERE id=?",
                     (token, role, existing["id"]))
    else:
        conn.execute(
            "INSERT INTO users(tenant_id,email,password_hash,role,invite_token,invite_accepted) "
            "VALUES(?,?,?,?,?,0)",
            (tenant_id, email.lower(), "", role, token)
        )
    conn.commit()
    conn.close()
    return token


def accept_invite(token: str, password: str, full_name: str = "") -> dict:
    from werkzeug.security import generate_password_hash
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM users WHERE invite_token=? AND invite_accepted=0", (token,)
    ).fetchone()
    if not row:
        conn.close()
        return None
    conn.execute(
        "UPDATE users SET password_hash=?,full_name=?,invite_accepted=1,invite_token=NULL WHERE id=?",
        (generate_password_hash(password), full_name, row["id"])
    )
    conn.commit()
    conn.close()
    return dict(row)


def email_exists_in_platform(email: str) -> bool:
    conn = get_db()
    row = conn.execute("SELECT 1 FROM users WHERE email=?", (email.lower(),)).fetchone()
    conn.close()
    return row is not None


# ─── SaaS: tenant-scoped data-freshness ──────────────────────────────────────

def get_data_freshness_for_tenant(tenant_id: int) -> list:
    conn = get_db()
    rows = conn.execute("""
        SELECT cloud_provider,
               MAX(date)       AS latest_date,
               MAX(created_at) AS last_ingested,
               COUNT(*)        AS record_count
        FROM cost_data WHERE tenant_id=?
        GROUP BY cloud_provider
    """, (tenant_id,)).fetchall()
    conn.close()
    now = datetime.utcnow()
    result = []
    lag_map = {"aws": 48, "gcp": 72, "azure": 24}
    for r in rows:
        d = dict(r)
        expected_lag_hrs = lag_map.get(d["cloud_provider"], 24)
        d["expected_lag_hrs"] = expected_lag_hrs
        if d["latest_date"]:
            try:
                latest = datetime.strptime(d["latest_date"], "%Y-%m-%d")
                lag_days = (now - latest).days
                d["lag_days"] = lag_days
                d["is_stale"] = lag_days > (expected_lag_hrs / 24 + 1)
            except Exception:
                d["lag_days"] = None
                d["is_stale"] = False
        result.append(d)
    return result


# ─── AWS One-Click Setup Token helpers ───────────────────────────────────────

def create_aws_setup_token(tenant_id: int) -> str:
    import uuid as _uuid
    from datetime import timedelta
    token = str(_uuid.uuid4())
    expires = (datetime.utcnow() + timedelta(minutes=30)).isoformat()
    conn = get_db()
    conn.execute(
        "INSERT INTO aws_setup_tokens (token, tenant_id, expires_at) VALUES (?, ?, ?)",
        (token, tenant_id, expires)
    )
    conn.commit()
    conn.close()
    return token


def validate_aws_setup_token(token: str) -> dict:
    """Returns token row if valid (not expired, not used), else None."""
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM aws_setup_tokens WHERE token=?", (token,)
    ).fetchone()
    conn.close()
    if not row:
        return None
    if row["used"]:
        return None
    if datetime.utcnow().isoformat() > row["expires_at"]:
        return None
    return dict(row)


def consume_aws_setup_token(token: str, provider_id: str, status: str = "connected"):
    conn = get_db()
    conn.execute(
        "UPDATE aws_setup_tokens SET used=1, status=?, provider_id=? WHERE token=?",
        (status, provider_id, token)
    )
    conn.commit()
    conn.close()


def get_aws_setup_token_status(token: str) -> dict:
    conn = get_db()
    row = conn.execute(
        "SELECT status, provider_id, used, expires_at FROM aws_setup_tokens WHERE token=?",
        (token,)
    ).fetchone()
    conn.close()
    if not row:
        return {"status": "invalid"}
    if datetime.utcnow().isoformat() > row["expires_at"] and not row["used"]:
        return {"status": "expired"}
    return {"status": row["status"], "provider_id": row["provider_id"], "used": row["used"]}


# ─── Azure One-Click Setup Token helpers ─────────────────────────────────────

def create_azure_setup_token(tenant_id: int) -> str:
    import uuid as _uuid
    from datetime import timedelta
    token = str(_uuid.uuid4())
    expires = (datetime.utcnow() + timedelta(minutes=30)).isoformat()
    conn = get_db()
    conn.execute(
        "INSERT INTO azure_setup_tokens (token, tenant_id, expires_at) VALUES (?, ?, ?)",
        (token, tenant_id, expires)
    )
    conn.commit()
    conn.close()
    return token


def validate_azure_setup_token(token: str) -> dict:
    """Returns token row if valid (not expired, not used), else None."""
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM azure_setup_tokens WHERE token=?", (token,)
    ).fetchone()
    conn.close()
    if not row:
        return None
    if row["used"]:
        return None
    if datetime.utcnow().isoformat() > row["expires_at"]:
        return None
    return dict(row)


def consume_azure_setup_token(token: str, provider_id: str, status: str = "connected"):
    conn = get_db()
    conn.execute(
        "UPDATE azure_setup_tokens SET used=1, status=?, provider_id=? WHERE token=?",
        (status, provider_id, token)
    )
    conn.commit()
    conn.close()


def get_azure_setup_token_status(token: str) -> dict:
    conn = get_db()
    row = conn.execute(
        "SELECT status, provider_id, used, expires_at FROM azure_setup_tokens WHERE token=?",
        (token,)
    ).fetchone()
    conn.close()
    if not row:
        return {"status": "invalid"}
    if datetime.utcnow().isoformat() > row["expires_at"] and not row["used"]:
        return {"status": "expired"}
    return {"status": row["status"], "provider_id": row["provider_id"], "used": row["used"]}


# ─── GCP One-Click Setup Token helpers ───────────────────────────────────────

def create_gcp_setup_token(tenant_id: int) -> str:
    import uuid as _uuid
    from datetime import timedelta
    token = str(_uuid.uuid4())
    expires = (datetime.utcnow() + timedelta(minutes=30)).isoformat()
    conn = get_db()
    conn.execute(
        "INSERT INTO gcp_setup_tokens (token, tenant_id, expires_at) VALUES (?, ?, ?)",
        (token, tenant_id, expires)
    )
    conn.commit()
    conn.close()
    return token


def validate_gcp_setup_token(token: str) -> dict:
    """Returns token row if valid (not expired, not used), else None."""
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM gcp_setup_tokens WHERE token=?", (token,)
    ).fetchone()
    conn.close()
    if not row:
        return None
    if row["used"]:
        return None
    if datetime.utcnow().isoformat() > row["expires_at"]:
        return None
    return dict(row)


def consume_gcp_setup_token(token: str, provider_id: str, status: str = "connected"):
    conn = get_db()
    conn.execute(
        "UPDATE gcp_setup_tokens SET used=1, status=?, provider_id=? WHERE token=?",
        (status, provider_id, token)
    )
    conn.commit()
    conn.close()


def get_gcp_setup_token_status(token: str) -> dict:
    conn = get_db()
    row = conn.execute(
        "SELECT status, provider_id, used, expires_at FROM gcp_setup_tokens WHERE token=?",
        (token,)
    ).fetchone()
    conn.close()
    if not row:
        return {"status": "invalid"}
    if datetime.utcnow().isoformat() > row["expires_at"] and not row["used"]:
        return {"status": "expired"}
    return {"status": row["status"], "provider_id": row["provider_id"], "used": row["used"]}


# ─── AWS CloudFormation connect helpers ──────────────────────────────────────

def get_or_create_aws_external_id(tenant_id: int, provider_id: str = None) -> str:
    """Return existing external_id for this tenant's AWS provider, or generate a new one."""
    import uuid as _uuid
    conn = get_db()
    if provider_id:
        row = conn.execute(
            "SELECT id, external_id FROM cloud_providers WHERE provider_type='aws' AND provider_id=? AND tenant_id=?",
            (provider_id, tenant_id)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT id, external_id FROM cloud_providers WHERE provider_type='aws' AND tenant_id=? ORDER BY id LIMIT 1",
            (tenant_id,)
        ).fetchone()

    if row and row["external_id"]:
        conn.close()
        return row["external_id"]

    new_id = str(_uuid.uuid4())
    if row:
        conn.execute("UPDATE cloud_providers SET external_id=? WHERE id=?", (new_id, row["id"]))
        conn.commit()
    conn.close()
    return new_id


def save_aws_handshake(tenant_id: int, provider_id: str, role_arn: str,
                       cur_bucket: str, cur_report_name: str, status: str = "connected"):
    conn = get_db()
    row = conn.execute(
        "SELECT id FROM cloud_providers WHERE provider_type='aws' AND provider_id=? AND tenant_id=?",
        (provider_id, tenant_id)
    ).fetchone()
    if row:
        conn.execute(
            "UPDATE cloud_providers SET role_arn=?, cur_bucket=?, cur_report_name=?, handshake_status=? WHERE id=?",
            (role_arn, cur_bucket, cur_report_name, status, row["id"])
        )
    else:
        conn.execute(
            "INSERT INTO cloud_providers(provider_type, name, provider_id, credentials_json, tenant_id, role_arn, cur_bucket, cur_report_name, handshake_status) "
            "VALUES('aws', ?, ?, '{}', ?, ?, ?, ?, ?)",
            (f"AWS {provider_id}", provider_id, tenant_id, role_arn, cur_bucket, cur_report_name, status)
        )
    conn.commit()
    conn.close()


def get_aws_connection_status(tenant_id: int, provider_id: str = None) -> dict:
    conn = get_db()
    if provider_id:
        row = conn.execute(
            "SELECT * FROM cloud_providers WHERE provider_type='aws' AND provider_id=? AND tenant_id=?",
            (provider_id, tenant_id)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM cloud_providers WHERE provider_type='aws' AND tenant_id=? ORDER BY id LIMIT 1",
            (tenant_id,)
        ).fetchone()
    conn.close()
    if not row:
        return {"status": "not_connected", "role_arn": "", "cur_bucket": ""}
    return {
        "status": row["handshake_status"] or "not_connected",
        "role_arn": row["role_arn"] or "",
        "cur_bucket": row["cur_bucket"] or "",
        "cur_report_name": row["cur_report_name"] or "",
        "provider_id": row["provider_id"],
        "external_id": row["external_id"] or "",
    }


# ─── Client tagging & cost allocation ────────────────────────────────────────

# Report sections a client report can include. All enabled by default.
CLIENT_REPORT_SECTIONS = ["top_services", "by_cloud", "by_user", "trend", "manual"]


def _parse_report_sections(raw):
    """Stored JSON list of enabled section keys -> list. Empty/unset = all sections
    (backward compatible: existing clients keep showing everything)."""
    if not raw:
        return list(CLIENT_REPORT_SECTIONS)
    try:
        val = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(val, list):
            return [s for s in val if s in CLIENT_REPORT_SECTIONS]
    except Exception:
        pass
    return list(CLIENT_REPORT_SECTIONS)


def _client_row_to_dict(row):
    d = dict(row)
    if "report_sections" in d:
        d["report_sections"] = _parse_report_sections(d.get("report_sections"))
    else:
        d["report_sections"] = list(CLIENT_REPORT_SECTIONS)
    return d


def create_client(name: str, tenant_id: int, report_sections=None) -> int:
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO clients(tenant_id, name, report_sections) VALUES(?, ?, ?)",
        (tenant_id, name.strip(), json.dumps(report_sections) if report_sections is not None else "")
    )
    client_id = cur.lastrowid
    conn.commit()
    conn.close()
    return client_id


def get_clients(tenant_id: int) -> list:
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM clients WHERE tenant_id=? ORDER BY name",
        (tenant_id,)
    ).fetchall()
    conn.close()
    return [_client_row_to_dict(r) for r in rows]


def get_scheduled_clients() -> list:
    """Return clients (any tenant) that have a recurring report schedule configured."""
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM clients WHERE schedule IS NOT NULL AND schedule != 'none' ORDER BY id"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_client(client_id: int, tenant_id: int) -> dict:
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM clients WHERE id=? AND tenant_id=?",
        (client_id, tenant_id)
    ).fetchone()
    conn.close()
    return _client_row_to_dict(row) if row else None


def update_client(client_id: int, name: str, tenant_id: int, report_sections=None):
    conn = get_db()
    if report_sections is not None:
        conn.execute(
            "UPDATE clients SET name=?, report_sections=? WHERE id=? AND tenant_id=?",
            (name.strip(), json.dumps(report_sections), client_id, tenant_id)
        )
    else:
        conn.execute(
            "UPDATE clients SET name=? WHERE id=? AND tenant_id=?",
            (name.strip(), client_id, tenant_id)
        )
    conn.commit()
    conn.close()


def update_client_schedule(client_id: int, recipients: str, schedule: str,
                           schedule_day: int, schedule_hour: int, tenant_id: int,
                           schedule_tz: str = "UTC", schedule_minute: int = 0):
    conn = get_db()
    conn.execute(
        "UPDATE clients SET recipients=?, schedule=?, schedule_day=?, schedule_hour=?, schedule_minute=?, schedule_tz=? "
        "WHERE id=? AND tenant_id=?",
        (recipients.strip(), schedule, schedule_day, schedule_hour, schedule_minute, schedule_tz, client_id, tenant_id)
    )
    conn.commit()
    conn.close()


def mark_client_report_sent(client_id: int):
    conn = get_db()
    conn.execute(
        "UPDATE clients SET last_sent=? WHERE id=?",
        (datetime.now().isoformat(), client_id)
    )
    conn.commit()
    conn.close()


# ─── Client report schedules (multiple per client) ────────────────────────────

def get_client_report_schedules(client_id: int, tenant_id: int) -> list:
    """All schedules configured for one client (for the Clients-page list view)."""
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM client_report_schedules WHERE client_id=? AND tenant_id=? ORDER BY id",
        (client_id, tenant_id)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def create_client_report_schedule(client_id: int, tenant_id: int, name: str, recipients: str,
                                  schedule: str, schedule_day: int, schedule_hour: int,
                                  schedule_tz: str = "UTC", schedule_minute: int = 0,
                                  enabled: bool = True, data_lag_days: int = 0) -> int:
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO client_report_schedules (client_id, tenant_id, name, recipients, schedule, "
        "schedule_day, schedule_hour, schedule_minute, schedule_tz, enabled, data_lag_days) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (client_id, tenant_id, name.strip(), recipients.strip(), schedule, schedule_day,
         schedule_hour, schedule_minute, schedule_tz, 1 if enabled else 0, data_lag_days)
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def update_client_report_schedule(schedule_id: int, client_id: int, tenant_id: int, name: str,
                                  recipients: str, schedule: str, schedule_day: int, schedule_hour: int,
                                  schedule_tz: str = "UTC", schedule_minute: int = 0, enabled: bool = True,
                                  data_lag_days: int = 0) -> bool:
    conn = get_db()
    cur = conn.execute(
        "UPDATE client_report_schedules SET name=?, recipients=?, schedule=?, schedule_day=?, "
        "schedule_hour=?, schedule_minute=?, schedule_tz=?, enabled=?, data_lag_days=? "
        "WHERE id=? AND client_id=? AND tenant_id=?",
        (name.strip(), recipients.strip(), schedule, schedule_day, schedule_hour, schedule_minute,
         schedule_tz, 1 if enabled else 0, data_lag_days, schedule_id, client_id, tenant_id)
    )
    conn.commit()
    affected = cur.rowcount > 0
    conn.close()
    return affected


def delete_client_report_schedule(schedule_id: int, client_id: int, tenant_id: int) -> bool:
    conn = get_db()
    cur = conn.execute(
        "DELETE FROM client_report_schedules WHERE id=? AND client_id=? AND tenant_id=?",
        (schedule_id, client_id, tenant_id)
    )
    conn.commit()
    affected = cur.rowcount > 0
    conn.close()
    return affected


def mark_client_schedule_sent(schedule_id: int):
    conn = get_db()
    conn.execute(
        "UPDATE client_report_schedules SET last_sent=? WHERE id=?",
        (datetime.now().isoformat(), schedule_id)
    )
    conn.commit()
    conn.close()


def get_all_active_client_schedules() -> list:
    """All enabled, non-'none' client schedules (any tenant) with the client's
    name attached, for the auto-send scheduler loop."""
    conn = get_db()
    rows = conn.execute(
        "SELECT crs.*, c.name AS client_name FROM client_report_schedules crs "
        "JOIN clients c ON c.id = crs.client_id "
        "WHERE crs.enabled=1 AND crs.schedule != 'none' AND TRIM(COALESCE(crs.recipients,'')) != '' "
        "ORDER BY crs.client_id, crs.id"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def delete_client(client_id: int, tenant_id: int):
    conn = get_db()
    conn.execute("DELETE FROM client_mappings WHERE client_id=?", (client_id,))
    conn.execute("DELETE FROM clients WHERE id=? AND tenant_id=?", (client_id, tenant_id))
    conn.commit()
    conn.close()


def get_client_mappings(client_id: int) -> list:
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM client_mappings WHERE client_id=? ORDER BY id",
        (client_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def upsert_client_mappings(client_id: int, mappings: list):
    """Replace all mappings for a client. mappings: [{cloud, filter_type, value}]"""
    conn = get_db()
    conn.execute("DELETE FROM client_mappings WHERE client_id=?", (client_id,))
    for m in mappings:
        cloud = (m.get("cloud") or "azure").strip().lower()
        filter_type = (m.get("filter_type") or "").strip()
        value = (m.get("value") or "").strip()
        if filter_type in ("subscription_id", "resource_group", "service_name", "resource_name",
                           "oc_item", "oc_category", "oc_team") and value:
            conn.execute(
                "INSERT INTO client_mappings(client_id, cloud, filter_type, value) VALUES(?,?,?,?)",
                (client_id, cloud, filter_type, value)
            )
    conn.commit()
    conn.close()


def get_client_costs(client_id: int, date_from: str, date_to: str, tenant_id: int, reporting_currency: str = None) -> dict:
    """Return cost summary for a client based on its mappings.

    reporting_currency: when set, every cost_data row is converted from its
    own native currency into this one before summing (same mechanism the
    dashboard uses — see _converted_cost_sql). Left as None by default so
    existing callers (e.g. the raw Client Cost Allocation UI API) are
    completely unaffected; only pass it where converted totals are wanted."""
    mappings = get_client_mappings(client_id)
    if not mappings:
        return {"total": 0, "by_service": [], "by_subscription": [], "trend": []}

    conn = get_db()
    _cost = _converted_cost_sql(reporting_currency)

    # Build OR conditions from mappings
    conditions = []
    params = []
    for m in mappings:
        cond, plist = _mapping_condition(m["filter_type"], m["value"])
        conditions.append(cond)
        params.extend(plist)

    mapping_clause = "(" + " OR ".join(conditions) + ")"
    base_params = [date_from, date_to, tenant_id] + params

    total_row = conn.execute(
        f"SELECT COALESCE(SUM({_cost}),0) as total FROM cost_data "
        f"WHERE substr(date,1,10)>=? AND substr(date,1,10)<=? AND tenant_id=? AND {mapping_clause}",
        base_params
    ).fetchone()

    by_service = conn.execute(
        f"SELECT service_name, COALESCE(SUM({_cost}),0) as total FROM cost_data "
        f"WHERE substr(date,1,10)>=? AND substr(date,1,10)<=? AND tenant_id=? AND {mapping_clause} "
        f"GROUP BY service_name ORDER BY total DESC LIMIT 10",
        base_params
    ).fetchall()

    # Top resource groups (RG / project / region — whatever cost_data.resource_group holds)
    by_rg = conn.execute(
        f"SELECT resource_group, COALESCE(SUM({_cost}),0) as total FROM cost_data "
        f"WHERE substr(date,1,10)>=? AND substr(date,1,10)<=? AND tenant_id=? AND {mapping_clause} "
        f"AND resource_group IS NOT NULL AND resource_group!='' "
        f"GROUP BY resource_group ORDER BY total DESC LIMIT 10",
        base_params
    ).fetchall()

    by_subscription = conn.execute(
        f"SELECT subscription_id, COALESCE(SUM({_cost}),0) as total FROM cost_data "
        f"WHERE substr(date,1,10)>=? AND substr(date,1,10)<=? AND tenant_id=? AND {mapping_clause} "
        f"GROUP BY subscription_id ORDER BY total DESC",
        base_params
    ).fetchall()

    trend = conn.execute(
        f"SELECT substr(date,1,10) as date, COALESCE(SUM({_cost}),0) as total FROM cost_data "
        f"WHERE substr(date,1,10)>=? AND substr(date,1,10)<=? AND tenant_id=? AND {mapping_clause} "
        f"GROUP BY substr(date,1,10) ORDER BY substr(date,1,10)",
        base_params
    ).fetchall()

    # Per-cloud breakdown — straight from cost_data's cloud_provider (don't infer
    # the cloud from mappings, which defaults to azure for non-subscription maps).
    by_cloud = conn.execute(
        f"SELECT cloud_provider, COALESCE(SUM({_cost}),0) as total FROM cost_data "
        f"WHERE substr(date,1,10)>=? AND substr(date,1,10)<=? AND tenant_id=? AND {mapping_clause} "
        f"GROUP BY cloud_provider ORDER BY total DESC",
        base_params
    ).fetchall()

    # Per-resource breakdown (e.g. Cursor per-user, Azure/AWS per-resource). No
    # HAVING total>0 filter — Cursor users with $0 on-demand still carry included
    # (plan) cost, so every mapped user should appear.
    by_resource = conn.execute(
        f"SELECT resource_name, COALESCE(SUM({_cost}),0) as total FROM cost_data "
        f"WHERE substr(date,1,10)>=? AND substr(date,1,10)<=? AND tenant_id=? AND {mapping_clause} "
        f"AND resource_name IS NOT NULL AND resource_name!='' "
        f"GROUP BY resource_name ORDER BY total DESC LIMIT 100",
        base_params
    ).fetchall()

    # Cursor's own tables (cursor_users.spend_cents/included_cents) are always
    # USD-denominated, unlike cost_data which carries its own per-row currency
    # — convert these explicitly rather than via _converted_cost_sql, which
    # only applies to cost_data columns.
    def _conv_usd(v):
        if not reporting_currency:
            return v
        from currency import convert as _fx_convert
        return _fx_convert(v, "USD", reporting_currency)

    # Included (plan-covered) cost per Cursor user — cost_data holds on-demand only;
    # included lives in cursor_users (keyed by name and/or email).
    incl_map = {}
    try:
        for u in conn.execute(
            "SELECT name, email, COALESCE(included_cents,0) ic FROM cursor_users WHERE tenant_id IS ?",
            (tenant_id,)
        ).fetchall():
            ic = round(_conv_usd((u["ic"] or 0) / 100.0), 2)
            if u["name"]:  incl_map[u["name"]] = ic
            if u["email"]: incl_map[u["email"]] = ic
    except Exception:
        pass

    CURSOR_SEAT_INCLUDED = _conv_usd(20.0)  # Cursor Business plan includes $20 of usage per seat
    def _res_item(r):
        od    = round(r["total"], 2)
        incl  = incl_map.get(r["resource_name"], 0)            # combined included+free
        inc_u = round(min(CURSOR_SEAT_INCLUDED, incl), 2) if incl else 0  # within $20 plan
        free  = round(max(0.0, incl - inc_u), 2)               # beyond $20, still free
        return {"name": r["resource_name"], "cost": od, "ondemand": od,
                "included": incl, "included_usage": inc_u, "free_usage": free,
                "total": round(od + incl, 2)}

    by_resource_items = [_res_item(r) for r in by_resource]

    # If this client maps one or more Cursor teams (Team/Account dimension), make the
    # per-user breakdown show the FULL team roster from cursor_users — including
    # members with no cost_data row at all — so every seat appears in the report.
    cursor_teams = [m["value"] for m in mappings
                    if (m["cloud"] or "").lower() == "cursor" and m["filter_type"] == "subscription_id" and m["value"]]
    if cursor_teams:
        have = {(it["name"] or "").lower() for it in by_resource_items}
        ph = ",".join("?" * len(cursor_teams))
        try:
            roster = conn.execute(
                f"SELECT name, email, COALESCE(spend_cents,0) sc, COALESCE(included_cents,0) ic "
                f"FROM cursor_users WHERE tenant_id IS ? AND account IN ({ph})",
                [tenant_id] + cursor_teams
            ).fetchall()
        except Exception:
            roster = []
        for u in roster:
            nm = u["name"] or u["email"] or "Member"
            if nm.lower() in have:
                continue
            have.add(nm.lower())
            # Member absent from the period's cost_data — use the cursor_users snapshot
            # (its on-demand isn't in cost_data, so no double-count) so they still appear.
            od   = round(_conv_usd((u["sc"] or 0) / 100.0), 2)
            incl = round(_conv_usd((u["ic"] or 0) / 100.0), 2)
            inc_u = round(min(CURSOR_SEAT_INCLUDED, incl), 2) if incl else 0
            free  = round(max(0.0, incl - inc_u), 2)
            by_resource_items.append({"name": nm, "cost": od, "ondemand": od, "included": incl,
                                      "included_usage": inc_u, "free_usage": free, "total": round(od + incl, 2)})
        by_resource_items.sort(key=lambda x: (-x["ondemand"], -x["included"], (x["name"] or "").lower()))

    conn.close()
    return {
        "total": round(total_row["total"], 2),
        "by_service": [{"name": r["service_name"] or "Unknown", "cost": round(r["total"], 2)} for r in by_service],
        "by_rg": [{"name": r["resource_group"] or "Unknown", "cost": round(r["total"], 2)} for r in by_rg],
        "by_subscription": [{"subscription_id": r["subscription_id"], "cost": round(r["total"], 2)} for r in by_subscription],
        "by_cloud": [{"cloud": r["cloud_provider"] or "unknown", "cost": round(r["total"], 2)} for r in by_cloud],
        "by_resource": by_resource_items,
        "trend": [{"date": r["date"], "cost": round(r["total"], 2)} for r in trend],
        "cursor_seat_included": CURSOR_SEAT_INCLUDED,
    }


# Delimiter for a resource-group value scoped to a subscription:
# "<subscription_id><resource_group>". Used when the same RG name exists in
# more than one subscription so the mapping doesn't accidentally match both.
_MAP_SUBSEP = ""


def _mapping_condition(filter_type: str, value: str, prefix: str = "") -> tuple:
    """Return (sql_condition, [params]) for a single mapping row.
    `prefix` (e.g. "cd.") qualifies the cost_data column names for callers that
    JOIN cost_data against another table sharing a column name (e.g.
    subscriptions.subscription_id), to avoid an ambiguous-column SQL error."""
    if (filter_type or "").startswith("oc_"):
        # "Other Costs" mappings (oc_item / oc_category / oc_team) match manual_costs,
        # NOT cloud cost_data — so they never contribute to the cloud SQL filter.
        return ("1=0", [])
    if filter_type == "subscription_id":
        return (f"{prefix}subscription_id = ?", [value])
    elif filter_type == "service_name":
        return (f"LOWER({prefix}service_name) = LOWER(?)", [value])
    elif filter_type == "resource_name":  # e.g. Cursor per-user, Azure/AWS per-resource
        return (f"LOWER({prefix}resource_name) = LOWER(?)", [value])
    else:  # resource_group — may be scoped to a specific subscription (compound value)
        if value and _MAP_SUBSEP in value:
            sub_id, rg = value.split(_MAP_SUBSEP, 1)
            return (f"({prefix}subscription_id = ? AND LOWER({prefix}resource_group) = LOWER(?))", [sub_id, rg])
        return (f"LOWER({prefix}resource_group) = LOWER(?)", [value])


def build_client_sql_filter(client_id: int, prefix: str = "") -> tuple:
    """Return (sql_fragment, params) for injecting into cost_data queries.
    Returns ('', []) if client has no mappings. Pass `prefix` (e.g. "cd.") when
    the target query joins cost_data against another table that shares a
    column name (e.g. subscriptions.subscription_id) — see _mapping_condition.
    """
    mappings = get_client_mappings(client_id)
    if not mappings:
        return ("", [])
    conditions = []
    params = []
    for m in mappings:
        cond, plist = _mapping_condition(m["filter_type"], m["value"], prefix=prefix)
        conditions.append(cond)
        params.extend(plist)
    return ("AND (" + " OR ".join(conditions) + ")", params)


# ─── Manually-added costs ─────────────────────────────────────────────────

MANUAL_COST_CATEGORIES = [
    "SaaS Subscription", "Software License", "Support / Maintenance",
    "Consulting / Professional Services", "Hosting / Domain", "Security / Compliance Tool",
    "Monitoring / Observability", "Other",
]


def create_manual_cost(data: dict, tenant_id: int) -> int:
    conn = get_db()
    cur = conn.execute(
        """INSERT INTO manual_costs
           (tenant_id, client_id, item_name, category, amount, currency, cost_month, recurring, notes, team, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
        (tenant_id, data.get("client_id") or None, data["item_name"].strip(),
         data.get("category") or "Other", float(data.get("amount") or 0),
         (data.get("currency") or "USD").upper(), data["cost_month"],
         1 if data.get("recurring") else 0, data.get("notes", ""), (data.get("team") or "").strip())
    )
    mc_id = cur.lastrowid
    conn.commit()
    conn.close()
    return mc_id


def update_manual_cost(mc_id: int, data: dict, tenant_id: int):
    conn = get_db()
    conn.execute(
        """UPDATE manual_costs SET client_id=?, item_name=?, category=?, amount=?, currency=?,
           cost_month=?, recurring=?, notes=?, team=?, updated_at=CURRENT_TIMESTAMP
           WHERE id=? AND tenant_id=?""",
        (data.get("client_id") or None, data["item_name"].strip(), data.get("category") or "Other",
         float(data.get("amount") or 0), (data.get("currency") or "USD").upper(),
         data["cost_month"], 1 if data.get("recurring") else 0, data.get("notes", ""),
         (data.get("team") or "").strip(), mc_id, tenant_id)
    )
    conn.commit()
    conn.close()


def delete_manual_cost(mc_id: int, tenant_id: int):
    conn = get_db()
    conn.execute("DELETE FROM manual_costs WHERE id=? AND tenant_id=?", (mc_id, tenant_id))
    conn.commit()
    conn.close()


def get_manual_costs(tenant_id: int, client_id=None, month: str = None) -> list:
    """Return manual cost entries for a tenant, optionally filtered by client
    and month. A 'recurring' entry counts for every month from its cost_month
    onward; a one-off entry counts only for its own cost_month."""
    conn = get_db()
    query = "SELECT mc.*, c.name AS client_name FROM manual_costs mc LEFT JOIN clients c ON c.id = mc.client_id WHERE mc.tenant_id=?"
    params = [tenant_id]
    if client_id is not None:
        query += " AND mc.client_id=?"
        params.append(client_id)
    if month:
        query += " AND (mc.cost_month=? OR (mc.recurring=1 AND mc.cost_month<=?))"
        params += [month, month]
    query += " ORDER BY mc.cost_month DESC, mc.id DESC"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_client_manual_costs(client_id: int, tenant_id: int, month: str = None) -> list:
    """Manual/other costs attributed to a client: directly assigned (client_id) OR
    matched by the client's 'Other Costs' mappings (oc_item / oc_category / oc_team)."""
    items = {it["id"]: it for it in get_manual_costs(tenant_id, client_id=client_id, month=month)}
    oc_maps = [m for m in get_client_mappings(client_id) if (m.get("filter_type") or "").startswith("oc_")]
    if oc_maps:
        field_of = {"oc_item": "item_name", "oc_category": "category", "oc_team": "team"}
        targets = {}  # field -> set of lowercased target values
        for m in oc_maps:
            f = field_of.get(m["filter_type"])
            if f:
                targets.setdefault(f, set()).add((m["value"] or "").strip().lower())
        for it in get_manual_costs(tenant_id, client_id=None, month=month):
            if it["id"] in items:
                continue
            for f, vals in targets.items():
                if str(it.get(f) or "").strip().lower() in vals:
                    items[it["id"]] = it
                    break
    return list(items.values())


def get_manual_cost(mc_id: int, tenant_id: int) -> dict:
    conn = get_db()
    row = conn.execute("SELECT * FROM manual_costs WHERE id=? AND tenant_id=?", (mc_id, tenant_id)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_client_filter_values(cloud: str, filter_type: str, tenant_id: int) -> list:
    """Return selectable values for a given cloud + filter_type."""
    conn = get_db()
    cloud = (cloud or "azure").strip().lower()
    result = []

    if filter_type == "subscription_id":
        if cloud == "azure":
            rows = conn.execute(
                "SELECT subscription_id as value, name as label FROM subscriptions "
                "WHERE (tenant_id=? OR tenant_id IS NULL) ORDER BY name",
                (tenant_id,)
            ).fetchall()
            result = [{"value": r["value"], "label": r["label"] or r["value"]} for r in rows if r["value"]]
            # Azure accounts added via Cloud Providers (own SP credentials) live in
            # cloud_providers, not the legacy subscriptions table — union them in too.
            seen_ids = {r["value"] for r in result}
            azp_rows = conn.execute(
                "SELECT provider_id as value, name as label FROM cloud_providers "
                "WHERE provider_type='azure' AND (tenant_id=? OR tenant_id IS NULL)",
                (tenant_id,)
            ).fetchall()
            for r in azp_rows:
                if r["value"] and r["value"] not in seen_ids:
                    seen_ids.add(r["value"])
                    result.append({"value": r["value"], "label": r["label"] or r["value"]})
            result.sort(key=lambda x: x["label"].lower())
        else:
            # Non-Azure billing units. A cloud_provider is one entry, but a single
            # GCP billing account can span many projects (each its own
            # subscription_id in cost_data). AWS = one account per provider. So union
            # the configured providers (for friendly names + accounts with no data
            # yet) with every distinct billing unit actually present in cost_data.
            name_map = {}
            for p in conn.execute(
                "SELECT provider_id as pid, name FROM cloud_providers "
                "WHERE provider_type=? AND (tenant_id=? OR tenant_id IS NULL)",
                (cloud, tenant_id)
            ).fetchall():
                if p["pid"]:
                    name_map[p["pid"]] = p["name"] or p["pid"]
            units = [r["val"] for r in conn.execute(
                "SELECT DISTINCT subscription_id as val FROM cost_data "
                "WHERE cloud_provider=? AND (tenant_id=? OR tenant_id IS NULL) "
                "AND subscription_id IS NOT NULL AND subscription_id!='' ORDER BY subscription_id",
                (cloud, tenant_id)
            ).fetchall()]
            all_ids = list(dict.fromkeys(list(name_map.keys()) + units))
            result = sorted(
                [{"value": sid, "label": name_map.get(sid, sid)} for sid in all_ids],
                key=lambda x: x["label"].lower()
            )

    elif filter_type == "resource_name":
        rows = conn.execute(
            "SELECT DISTINCT resource_name as val FROM cost_data "
            "WHERE cloud_provider=? AND (tenant_id=? OR tenant_id IS NULL) "
            "AND resource_name IS NOT NULL AND resource_name!='' "
            "ORDER BY resource_name LIMIT 1000",
            (cloud, tenant_id)
        ).fetchall()
        result = [{"value": r["val"], "label": r["val"]} for r in rows]

    elif filter_type == "resource_group":
        rows = conn.execute(
            "SELECT DISTINCT subscription_id as sub, resource_group as val FROM cost_data "
            "WHERE cloud_provider=? AND (tenant_id=? OR tenant_id IS NULL) "
            "AND resource_group IS NOT NULL AND resource_group!='' "
            "ORDER BY resource_group LIMIT 1000",
            (cloud, tenant_id)
        ).fetchall()
        # Friendly subscription/account names for disambiguation labels.
        submap = {}
        for s in conn.execute(
            "SELECT subscription_id sid, name FROM subscriptions WHERE (tenant_id=? OR tenant_id IS NULL)",
            (tenant_id,),
        ).fetchall():
            if s["sid"]:
                submap[s["sid"]] = s["name"] or s["sid"]
        for s in conn.execute(
            "SELECT provider_id pid, name FROM cloud_providers WHERE (tenant_id=? OR tenant_id IS NULL)",
            (tenant_id,),
        ).fetchall():
            if s["pid"]:
                submap.setdefault(s["pid"], s["name"] or s["pid"])
        # Find RG names that appear in more than one subscription — only those need
        # to be split per-subscription (so a shared RG name doesn't match both).
        rg_subs = {}
        for r in rows:
            rg_subs.setdefault(r["val"], set()).add(r["sub"] or "")
        result, seen = [], set()
        for r in rows:
            rg, sub = r["val"], (r["sub"] or "")
            if len(rg_subs[rg]) > 1 and sub:
                val = f"{sub}{_MAP_SUBSEP}{rg}"
                if val in seen:
                    continue
                seen.add(val)
                result.append({"value": val, "label": f"{rg} · {submap.get(sub, sub[:12])}"})
            elif rg not in seen:
                seen.add(rg)
                result.append({"value": rg, "label": rg})

    elif filter_type == "service_name":
        rows = conn.execute(
            "SELECT DISTINCT service_name as val FROM cost_data "
            "WHERE cloud_provider=? AND (tenant_id=? OR tenant_id IS NULL) "
            "AND service_name IS NOT NULL AND service_name!='' "
            "ORDER BY service_name LIMIT 500",
            (cloud, tenant_id)
        ).fetchall()
        result = [{"value": r["val"], "label": r["val"]} for r in rows]

    elif filter_type in ("oc_item", "oc_category", "oc_team"):
        # "Other Costs" mapping dimensions — distinct values from manual_costs.
        col = {"oc_item": "item_name", "oc_category": "category", "oc_team": "team"}[filter_type]
        rows = conn.execute(
            f"SELECT DISTINCT {col} as val FROM manual_costs "
            f"WHERE tenant_id=? AND {col} IS NOT NULL AND {col}!='' ORDER BY {col} LIMIT 500",
            (tenant_id,)
        ).fetchall()
        result = [{"value": r["val"], "label": r["val"]} for r in rows]

    conn.close()
    return result


# ─── Tenant integrations (Integrations page) ─────────────────────────────────
# One row per (tenant, tool) instead of a column per tool-field. init_db()
# returns early on Postgres, so this schema is created by its own engine-aware
# helper that runs on both engines at startup.

_INTEGRATION_COLUMNS = (
    "plan", "seats", "cost", "cycle", "renewal", "owner", "budget",
    "alert_on", "remind_on",
)


# A fixed key for the Postgres advisory lock that serialises this migration.
_INTEGRATIONS_MIGRATION_LOCK = 8714203561

# Postgres raises these when two backends create the same object at once.
_DUPLICATE_OBJECT_CODES = ("42P07", "42710", "23505")


def _is_duplicate_object(exc):
    code = getattr(exc, "pgcode", None)
    if code in _DUPLICATE_OBJECT_CODES:
        return True
    msg = str(exc).lower()
    return ("already exists" in msg or "duplicate key" in msg
            or "unique constraint failed" in msg)          # sqlite


def _try_ddl(conn, sql):
    """Run one DDL statement, tolerating a concurrent worker that just ran it.

    On Postgres a failed statement aborts the surrounding transaction, so the
    rollback is required before anything else can run on this connection.
    """
    try:
        conn.execute(sql)
        conn.commit()
        return True
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        if _is_duplicate_object(exc):
            return False
        raise


def _table_present(conn, name):
    try:
        if DB_ENGINE == "postgres":
            row = conn.execute("SELECT to_regclass(%s)" % "'public." + name + "'").fetchone()
            return bool(row and row[0])
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        return row is not None
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def ensure_integrations_schema():
    """Create tenant_integrations and integration_alert_log if absent, then
    backfill from the old integration_settings columns.

    init_db() returns early on Postgres, so this runs on both engines at
    startup. Safe to call from every gunicorn worker at once.
    """
    conn = get_db()
    try:
        if _table_present(conn, "tenant_integrations") and \
                _table_present(conn, "integration_alert_log"):
            # Already migrated: issue no DDL at all, so repeat boots cannot race.
            pass
        else:
            if DB_ENGINE == "postgres":
                # Only one worker does the work; the others wait here and then
                # find the tables already present.
                try:
                    conn.execute("SELECT pg_advisory_lock(%d)" % _INTEGRATIONS_MIGRATION_LOCK).fetchone()
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass

            try:
                if DB_ENGINE == "postgres":
                    table_ddl = """
                        CREATE TABLE IF NOT EXISTS tenant_integrations (
                            id SERIAL PRIMARY KEY,
                            tenant_id INTEGER,
                            tool_id TEXT NOT NULL,
                            connected INTEGER DEFAULT 0,
                            credentials_json TEXT DEFAULT '{}',
                            plan TEXT DEFAULT '',
                            seats REAL DEFAULT 0,
                            cost REAL DEFAULT 0,
                            cycle TEXT DEFAULT 'monthly',
                            renewal TEXT DEFAULT '',
                            owner TEXT DEFAULT '',
                            budget REAL DEFAULT 0,
                            alert_on INTEGER DEFAULT 0,
                            remind_on INTEGER DEFAULT 1,
                            last_synced_at TEXT,
                            last_sync_error TEXT DEFAULT '',
                            updated_at TEXT,
                            CONSTRAINT tenant_integrations_unique UNIQUE (tenant_id, tool_id)
                        )
                    """
                    log_ddl = """
                        CREATE TABLE IF NOT EXISTS integration_alert_log (
                            id SERIAL PRIMARY KEY,
                            tenant_id INTEGER,
                            tool_id TEXT NOT NULL,
                            kind TEXT NOT NULL,
                            alert_key TEXT NOT NULL,
                            sent_at TEXT
                        )
                    """
                else:
                    table_ddl = """
                        CREATE TABLE IF NOT EXISTS tenant_integrations (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            tenant_id INTEGER,
                            tool_id TEXT NOT NULL,
                            connected INTEGER DEFAULT 0,
                            credentials_json TEXT DEFAULT '{}',
                            plan TEXT DEFAULT '',
                            seats REAL DEFAULT 0,
                            cost REAL DEFAULT 0,
                            cycle TEXT DEFAULT 'monthly',
                            renewal TEXT DEFAULT '',
                            owner TEXT DEFAULT '',
                            budget REAL DEFAULT 0,
                            alert_on INTEGER DEFAULT 0,
                            remind_on INTEGER DEFAULT 1,
                            last_synced_at TEXT,
                            last_sync_error TEXT DEFAULT '',
                            updated_at TEXT,
                            UNIQUE (tenant_id, tool_id)
                        )
                    """
                    log_ddl = """
                        CREATE TABLE IF NOT EXISTS integration_alert_log (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            tenant_id INTEGER,
                            tool_id TEXT NOT NULL,
                            kind TEXT NOT NULL,
                            alert_key TEXT NOT NULL,
                            sent_at TEXT
                        )
                    """

                _try_ddl(conn, table_ddl)
                _try_ddl(conn, "CREATE INDEX IF NOT EXISTS idx_tenant_integrations_tenant "
                               "ON tenant_integrations(tenant_id)")
                _try_ddl(conn, log_ddl)
                _try_ddl(conn, "CREATE INDEX IF NOT EXISTS idx_integration_alert_log_lookup "
                               "ON integration_alert_log(tenant_id, tool_id, kind, alert_key)")
            finally:
                if DB_ENGINE == "postgres":
                    try:
                        conn.execute("SELECT pg_advisory_unlock(%d)" % _INTEGRATIONS_MIGRATION_LOCK).fetchone()
                        conn.commit()
                    except Exception:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
    finally:
        conn.close()

    try:
        _backfill_tenant_integrations()
    except Exception as exc:                      # never block startup on a backfill
        print("[Integrations] Backfill skipped: %s" % exc)


def _backfill_tenant_integrations():
    """Copy the 7 pre-existing integrations out of integration_settings.

    Runs once per tenant/tool: a row that already exists is left alone, so a
    user editing a tool after the migration is never overwritten on restart.
    Atlassian is deliberately NOT migrated -- its credentials live in
    cloud_providers and drive the live cost sync; moving them would break it.

    Tolerant of a second worker doing the same thing at the same moment: each
    insert is committed on its own and a unique violation is treated as "the
    other worker got there first".
    """
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM integration_settings").fetchall()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
        return

    try:
        existing = set()
        for r in conn.execute("SELECT tenant_id, tool_id FROM tenant_integrations").fetchall():
            existing.add((r["tenant_id"], r["tool_id"]))
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
        return

    if not rows:
        conn.close()
        return

    now = datetime.utcnow().isoformat()
    made = 0

    def _put(tid, tool_id, creds, connected, seats=0, cost=0.0):
        nonlocal made
        if (tid, tool_id) in existing:
            return
        creds = {k: v for k, v in (creds or {}).items() if v}
        creds = _encrypt_secret_fields(tool_id, creds)
        try:
            conn.execute(
                "INSERT INTO tenant_integrations "
                "(tenant_id, tool_id, connected, credentials_json, seats, cost, cycle, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (tid, tool_id, 1 if connected else 0, json.dumps(creds),
                 seats or 0, cost or 0, "monthly", now),
            )
            conn.commit()
            made += 1
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            if not _is_duplicate_object(exc):
                raise
        existing.add((tid, tool_id))

    for row in rows:
        s = dict(row)
        tid = s.get("tenant_id") or 1

        _put(tid, "bitbucket",
             {"ws": s.get("bitbucket_workspace", ""), "token": s.get("bitbucket_token", "")},
             s.get("bitbucket_enabled"))
        # Flat monthly costs map to one "seat" priced at that amount, which keeps
        # the stored monthly total identical under seats x cost.
        _put(tid, "cursor", {"token": s.get("cursor_api_key", "")}, s.get("cursor_enabled"),
             seats=1 if (s.get("cursor_monthly_cost") or 0) else 0,
             cost=s.get("cursor_monthly_cost") or 0)
        _put(tid, "openai",
             {"org": s.get("openai_org_id", ""), "token": s.get("openai_api_key", "")},
             s.get("openai_enabled"))
        _put(tid, "twilio", {"token": s.get("twilio_api_key", "")}, s.get("twilio_enabled"),
             seats=1 if (s.get("twilio_monthly_cost") or 0) else 0,
             cost=s.get("twilio_monthly_cost") or 0)
        _put(tid, "sendgrid", {"token": s.get("sendgrid_api_key", "")}, s.get("sendgrid_enabled"),
             seats=1 if (s.get("sendgrid_monthly_cost") or 0) else 0,
             cost=s.get("sendgrid_monthly_cost") or 0)

        cg_seats = float(s.get("openai_chatgpt_seats") or 0)
        cg_total = float(s.get("openai_chatgpt_monthly") or 0)
        if cg_total or cg_seats:
            per_seat = (cg_total / cg_seats) if cg_seats else cg_total
            _put(tid, "chatgpt", {}, cg_total > 0,
                 seats=cg_seats or (1 if cg_total else 0), cost=round(per_seat, 2))

    conn.close()
    if made:
        print("[Integrations] Backfilled %d integration row(s) from integration_settings" % made)

    _encrypt_stored_credentials()


def _encrypt_secret_fields(tool_id, creds):
    """Encrypt whichever of a tool's fields the registry marks secret."""
    try:
        import crypto_box
        import integrations_registry as reg
    except Exception:
        return creds
    if not crypto_box.available():
        return creds
    secret_ids = set(reg.secret_field_ids(tool_id))
    return {k: (crypto_box.encrypt(v) if k in secret_ids else v)
            for k, v in (creds or {}).items()}


def _encrypt_stored_credentials():
    """One-time sweep: encrypt any secret still held in the clear.

    Idempotent -- encrypt() returns an already-encrypted value unchanged -- so
    this is safe to run on every boot and converges after the first.
    """
    try:
        import crypto_box
        import integrations_registry as reg
    except Exception:
        return
    if not crypto_box.available():
        return

    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT id, tool_id, credentials_json FROM tenant_integrations"
        ).fetchall()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
        return

    changed = 0
    for r in rows:
        try:
            creds = json.loads(r["credentials_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if not creds:
            continue
        secret_ids = set(reg.secret_field_ids(r["tool_id"]))
        updated = dict(creds)
        dirty = False
        for k in secret_ids:
            v = updated.get(k)
            if v and not crypto_box.is_encrypted(v):
                updated[k] = crypto_box.encrypt(v)
                dirty = True
        if not dirty:
            continue
        try:
            conn.execute("UPDATE tenant_integrations SET credentials_json=? WHERE id=?",
                         (json.dumps(updated), r["id"]))
            conn.commit()
            changed += 1
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass

    conn.close()
    if changed:
        print("[Integrations] Encrypted stored credentials on %d row(s)" % changed)


def get_tenant_integrations(tenant_id):
    """All saved integration rows for a tenant, keyed by tool_id.
    credentials_json is returned raw (secrets still encrypted)."""
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM tenant_integrations WHERE tenant_id IS ?", (tenant_id,)
        ).fetchall()
    except Exception:
        conn.close()
        return {}
    out = {}
    for r in rows:
        d = dict(r)
        try:
            d["credentials"] = json.loads(d.get("credentials_json") or "{}")
        except (TypeError, ValueError):
            d["credentials"] = {}
        d.pop("credentials_json", None)
        out[d["tool_id"]] = d
    conn.close()
    return out


def get_tenant_integration(tenant_id, tool_id):
    return get_tenant_integrations(tenant_id).get(tool_id)


def upsert_tenant_integration(tenant_id, tool_id, fields, credentials=None):
    """Insert or update one integration. `credentials` replaces the stored map
    when given (secrets must already be encrypted by the caller); omit it to
    leave saved credentials untouched."""
    conn = get_db()
    try:
        try:
            return _upsert_tenant_integration(conn, tenant_id, tool_id, fields, credentials)
        except Exception as exc:
            if not _is_duplicate_object(exc):
                raise
            # A double-submit inserted the row between our SELECT and INSERT.
            # It exists now, so the second pass takes the UPDATE branch.
            conn.rollback()
            return _upsert_tenant_integration(conn, tenant_id, tool_id, fields, credentials)
    finally:
        conn.close()


def _upsert_tenant_integration(conn, tenant_id, tool_id, fields, credentials):
    existing = conn.execute(
        "SELECT id, credentials_json FROM tenant_integrations WHERE tenant_id IS ? AND tool_id=?",
        (tenant_id, tool_id),
    ).fetchone()

    if credentials is None and existing:
        creds_str = existing["credentials_json"] or "{}"
    else:
        creds_str = json.dumps(credentials or {})

    now = datetime.utcnow().isoformat()
    sets = {
        "plan": fields.get("plan", ""),
        "seats": fields.get("seats", 0) or 0,
        "cost": fields.get("cost", 0) or 0,
        "cycle": fields.get("cycle", "monthly") or "monthly",
        "renewal": fields.get("renewal", "") or "",
        "owner": fields.get("owner", "") or "",
        "budget": fields.get("budget", 0) or 0,
        "alert_on": 1 if fields.get("alert_on") else 0,
        "remind_on": 1 if fields.get("remind_on") else 0,
        "connected": 1 if fields.get("connected") else 0,
    }

    if existing:
        conn.execute(
            "UPDATE tenant_integrations SET plan=?, seats=?, cost=?, cycle=?, renewal=?, "
            "owner=?, budget=?, alert_on=?, remind_on=?, connected=?, credentials_json=?, "
            "updated_at=? WHERE id=?",
            (sets["plan"], sets["seats"], sets["cost"], sets["cycle"], sets["renewal"],
             sets["owner"], sets["budget"], sets["alert_on"], sets["remind_on"],
             sets["connected"], creds_str, now, existing["id"]),
        )
        row_id = existing["id"]
    else:
        cur = conn.execute(
            "INSERT INTO tenant_integrations (tenant_id, tool_id, connected, credentials_json, "
            "plan, seats, cost, cycle, renewal, owner, budget, alert_on, remind_on, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tenant_id, tool_id, sets["connected"], creds_str, sets["plan"], sets["seats"],
             sets["cost"], sets["cycle"], sets["renewal"], sets["owner"], sets["budget"],
             sets["alert_on"], sets["remind_on"], now),
        )
        row_id = cur.lastrowid
    conn.commit()
    return row_id


def delete_tenant_integration(tenant_id, tool_id):
    conn = get_db()
    try:
        conn.execute("DELETE FROM tenant_integrations WHERE tenant_id IS ? AND tool_id=?",
                     (tenant_id, tool_id))
        conn.commit()
    finally:
        conn.close()


def record_integration_sync(tenant_id, tool_id, error=None):
    conn = get_db()
    try:
        conn.execute(
            "UPDATE tenant_integrations SET last_synced_at=?, last_sync_error=? "
            "WHERE tenant_id IS ? AND tool_id=?",
            (datetime.utcnow().isoformat(), error or "", tenant_id, tool_id),
        )
        conn.commit()
    finally:
        conn.close()


if __name__ == "__main__":
    init_db()
    print("Database setup complete.")
