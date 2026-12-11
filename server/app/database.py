# -*- coding: utf-8 -*-
"""
server/app/database.py
----------------------
SQLite wrapper for the Magnet Frame Pro license server.

Tables
------
* ``licenses``        — one row per serial key (paid, lifetime or trial).
* ``trials``          — tracks which machines have already started a trial.
* ``activations``     — one row per (serial_key, machine_id) attempt.
* ``events``          — full audit log of every license-related event.
* ``admin_users``     — admin accounts for the web dashboard.
* ``admin_sessions``  — server-side sessions for signed-in admins.

Event type strings used by the events table:
  activation_success, activation_failed, activation_machine_mismatch,
  activation_already_used,
  validation_success, validation_failed, validation_expired,
  trial_started, trial_already_used, trial_expired,
  yearly_expired, switched_to_demo, reset_machine, disabled_license,
  license_created, license_disabled, license_enabled, license_reset,
  license_extended, admin_login, admin_logout, admin_login_failed
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import sqlite3
from pathlib import Path
from typing import Iterator

from . import config as _cfg


# ---------------------------------------------------------------------------
# Database path resolution.
# Supports:
#   - Absolute path via DATABASE_PATH
#   - Relative path (resolved against server/ folder)
# ---------------------------------------------------------------------------
_SERVER_ROOT = Path(__file__).resolve().parent.parent  # → server/

_raw_db = _cfg.DATABASE_PATH or "licenses.db"
_db_path = Path(_raw_db)
if not _db_path.is_absolute():
    _db_path = _SERVER_ROOT / _db_path
DB_PATH: Path = _db_path


def _connect() -> sqlite3.Connection:
    """Open a new connection with sensible defaults.

    - ``check_same_thread=False`` lets a connection survive being handed
      between FastAPI worker threads (each request already gets its own
      connection via :func:`get_connection`, but this keeps us forward
      compatible with connection pooling).
    - ``timeout=15.0`` makes writes wait instead of failing with
      "database is locked" under normal WAL concurrency.
    """
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 15000;")
    return conn


@contextlib.contextmanager
def get_connection() -> Iterator[sqlite3.Connection]:
    """Context manager yielding a connection; commits on normal exit."""
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextlib.contextmanager
def immediate_transaction() -> Iterator[sqlite3.Connection]:
    """Yield a connection inside an IMMEDIATE write transaction.

    ``BEGIN IMMEDIATE`` takes the database's write lock up-front, so two
    concurrent credit mutations are fully serialized (the second waits on
    ``busy_timeout`` instead of reading a stale balance). Commits on normal
    exit, rolls back on any exception. Used for all money-mutating work so a
    check-then-debit can never race.
    """
    conn = _connect()
    conn.isolation_level = None  # take manual control of transactions
    try:
        conn.execute("BEGIN IMMEDIATE;")
        yield conn
        conn.execute("COMMIT;")
    except Exception:
        with contextlib.suppress(Exception):
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(r["name"] == column for r in rows)


def _add_column_if_missing(
    conn: sqlite3.Connection, table: str, column: str, ddl: str
) -> None:
    if not _column_exists(conn, table, column):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


# ---------------------------------------------------------------------------
# Password hashing helpers live here to avoid a circular import with auth.py
# during first-boot seeding.
# ---------------------------------------------------------------------------
def _hash_password(password: str) -> str:
    """Produce a ``pbkdf2_sha256$<iter>$<salt>$<hash>`` string."""
    import hashlib
    import base64
    import secrets as _secrets

    iterations = 200_000
    salt = _secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")
    digest_b64 = base64.b64encode(digest).decode("ascii")
    return f"pbkdf2_sha256${iterations}${salt_b64}${digest_b64}"


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def get_config(key: str, default: str = "") -> str:
    """Read a value from the generic ``config`` key/value table."""
    try:
        with get_connection() as conn:
            row = conn.execute(
                "SELECT value FROM config WHERE key = ?", (key,)
            ).fetchone()
        if row is not None:
            return str(row["value"])
    except Exception:
        pass
    return default


def set_config(key: str, value: str) -> None:
    """Upsert a value into the generic ``config`` key/value table."""
    with get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO config (key, value, updated_at) "
            "VALUES (?, ?, ?)",
            (key, str(value), _now_iso()),
        )


# ---------------------------------------------------------------------------
# Download counters (installer download tracking for the admin dashboard).
# ---------------------------------------------------------------------------
def record_download(filename: str) -> None:
    """Increment the download counter for one installer file (upsert)."""
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO download_counts (filename, count, last_download) "
            "VALUES (?, 1, ?) "
            "ON CONFLICT(filename) DO UPDATE SET "
            "count = count + 1, last_download = excluded.last_download",
            (filename, _now_iso()),
        )


def get_download_counts() -> list:
    """Return per-file download rows, most-downloaded first.

    Each row is a dict: ``{"filename", "count", "last_download"}``.
    """
    try:
        with get_connection() as conn:
            rows = conn.execute(
                "SELECT filename, count, last_download FROM download_counts "
                "ORDER BY count DESC, filename ASC"
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


def get_download_total() -> int:
    """Return the grand total of all installer downloads."""
    try:
        with get_connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(count), 0) AS total FROM download_counts"
            ).fetchone()
        return int(row["total"]) if row else 0
    except Exception:
        return 0


def _seed_default_plans(conn: sqlite3.Connection) -> None:
    """Insert the out-of-the-box subscription plans on first DB boot.

    The catalogue is intentionally short — admins can add/remove plans
    at any time from the ``/admin/plans`` dashboard page.
    """
    now = _now_iso()
    defaults = [
        # (name, days, license_type, price_ils, sort_order, is_system)
        # "תוכנית ניסיון" is flagged as system so the admin can edit its
        # fields but not delete it — it's the plan the desktop client's
        # "התחל תוכנית ניסיון" button maps to.
        #
        # The three website plans (חודשי / שנתי / שנתיים) carry a price that
        # MUST stay in sync with the hardcoded PLANS object in
        # ``server/site/index.html``. Other plans are admin-priced (0).
        ("תוכנית ניסיון",    14,   "trial_14_days", 0,    10, 1),
        ("חודשי",            30,   "yearly",        39,   20, 0),
        ("3 חודשים",         90,   "yearly",        0,    30, 0),
        ("6 חודשים",         180,  "yearly",        0,    40, 0),
        ("שנתי",             365,  "yearly",        399,  50, 0),
        # "שנתיים" (730 days) is the second/featured purchase-site card.
        # Changing this Hebrew name requires updating ``site/index.html`` too.
        ("שנתיים",           730,  "yearly",        599,  55, 0),
        ("לצמיתות",          None, "lifetime",      0,    60, 0),
    ]
    for name, days, lic_type, price_ils, sort_order, is_system in defaults:
        conn.execute(
            """
            INSERT OR IGNORE INTO subscription_plans
            (name, days, license_type, price_ils, is_active, sort_order,
             created_at, updated_at, is_system)
            VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?)
            """,
            (name, days, lic_type, price_ils, sort_order, now, now, is_system),
        )


# ---------------------------------------------------------------------------
# AILabTools filter catalogue (the real, user-approved filters).
# ---------------------------------------------------------------------------
# Three ready AILabTools endpoints — no free prompt. Routing metadata for each
# filter lives in ``params_json`` so no schema change is ever needed:
#   {"ailab_kind": <cartoon|emotion|emotion_all|emotion_adaptive>,
#    "image_field": <multipart field name for the image>,
#    "form": {<extra provider form fields: type / service_choice / ...>}}
#
# Phase 1 ships the 28 single-call filters (21 cartoon + 7 base emotion),
# enabled by default. The 4 "all faces" variants (face-analyzer orchestration
# + recompose) are Phase 2 and are NOT seeded yet.
#
# Pricing (all money is integer agorot — never float), admin-editable:
#   provider_credits = 20  (AILabTools bills ~20 credits / successful image)
#   worst-case supplier cost = 20 × $0.006 × 3.8 × 1.5 × 100 ≈ 69 agorot
#   cost_ceiling_agorot = 100  (1.00 ₪ — comfortably above worst-case)
#   sale_price_agorot   = 300 cartoon (3.00 ₪) · 200 emotion (2.00 ₪)
_AILAB_PA_PATH = "portrait/effects/portrait-animation"   # base url already ends /api
_AILAB_EE_PATH = "portrait/effects/emotion-editor"
_AILAB_CREDITS = 20
_AILAB_CEILING = 100

# (style code, Hebrew display name) — portrait-animation `type`
_AILAB_CARTOON_STYLES = [
    ("3d_cartoon", "תלת-ממד קרטון"),
    ("pixar", "פיקסאר"),
    ("pixar_plus", "פיקסאר פרו"),
    ("3d", "תלת-ממד"),
    ("amcartoon", "קומיקס אמריקאי"),
    ("ukiyoe_cartoon", "אוקיו-אה"),
    ("angel", "מלאך"),
    ("angel_plus", "מלאך פרו"),
    ("demon", "שד"),
    ("famous", "דמות מפורסמת"),
    ("3d_game", "דמות משחק תלת-ממד"),
    ("anime", "אנימה"),
    ("jpcartoon", "מנגה יפנית"),
    ("comic", "קומיקס"),
    ("handdrawn", "ציור יד"),
    ("sketch", "סקיצה"),
    ("claborate", "ציור סיני עדין"),
    ("hongkong", "קומיקס הונג-קונג"),
    ("animation3d", "אנימציה תלת-ממד"),
    ("classic_cartoon", "קרטון קלאסי"),
    ("artstyle", "סגנון אמנותי"),
]

# (name, Hebrew display name, service_choice) — emotion-editor
_AILAB_EMOTION_SERVICES = [
    ("smile", "חיוך", 3),
    ("dimple", "חיוך עם גומות", 10),
    ("grin", "חיוך רחב", 12),
    ("laugh", "צחוק גדול", 0),
    ("forced", "חיוך מאולץ", 16),
    ("pout", "שפתיים מכווצות", 1),
    ("teeth", "חיוך עם שיניים", 13),
]

# Legacy placeholder filters shipped in the first server cut — removed (only
# when never used) in favour of the real catalogue below.
_AILAB_OLD_PLACEHOLDERS = (
    "remove_bg", "colorize", "skin_beauty", "upscale", "face_enhance",
    "cartoon",
)


def _ailab_catalog_rows() -> list[tuple]:
    """Return the canonical Phase-1 catalogue as INSERT tuples.

    Tuple: (filter_key, display_name, provider_path, result_kind,
            provider_credits, sale_price, cost_ceiling, params_json,
            sort_order)
    """
    rows: list[tuple] = []
    # Emotions first (sort 10..), then cartoons (sort 100..).
    for i, (name, disp, svc) in enumerate(_AILAB_EMOTION_SERVICES):
        params = json.dumps(
            {"ailab_kind": "emotion", "image_field": "image_target",
             "form": {"service_choice": str(svc)}},
            ensure_ascii=False,
        )
        rows.append((f"emotion_{name}", disp, _AILAB_EE_PATH, "base64",
                     _AILAB_CREDITS, 200, _AILAB_CEILING, params, 10 + i))
    for i, (code, disp) in enumerate(_AILAB_CARTOON_STYLES):
        params = json.dumps(
            {"ailab_kind": "cartoon", "image_field": "image",
             "form": {"type": code}},
            ensure_ascii=False,
        )
        rows.append((f"cartoon_{code}", disp, _AILAB_PA_PATH, "image_url",
                     _AILAB_CREDITS, 300, _AILAB_CEILING, params, 100 + i))
    return rows


def _ensure_ailab_catalog(conn: sqlite3.Connection) -> None:
    """Idempotently install the real AILabTools catalogue.

    Runs on EVERY boot (not just first) so a redeploy brings new filters in:
      * removes the old placeholder filters, but only if they were never used
        (no ai_requests reference them) — keeps history intact;
      * INSERT OR IGNORE each canonical filter, so admin edits to prices /
        enabled / display names made in the dashboard are preserved across
        redeploys (existing rows are never overwritten here).
    """
    now = _now_iso()
    placeholders = ",".join("?" for _ in _AILAB_OLD_PLACEHOLDERS)
    # Drop the obsolete placeholder catalogue entries. Safe unconditionally:
    # ai_requests.filter_key has no FK to ai_filters, so any historical rows
    # that referenced these keys keep their recorded key + price untouched —
    # only the sellable catalogue entry goes away so it can't show in the app.
    conn.execute(
        f"DELETE FROM ai_filters WHERE filter_key IN ({placeholders})",
        _AILAB_OLD_PLACEHOLDERS,
    )
    for (key, name, path, kind, credits, sale, ceiling, params,
         sort_order) in _ailab_catalog_rows():
        conn.execute(
            """
            INSERT OR IGNORE INTO ai_filters
            (filter_key, display_name, provider, provider_path, result_kind,
             provider_credits, sale_price_agorot, cost_ceiling_agorot,
             params_json, is_enabled, sort_order, created_at, updated_at)
            VALUES (?, ?, 'ailabtools', ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (key, name, path, kind, credits, sale, ceiling, params,
             sort_order, now, now),
        )


def _ensure_ai_providers(conn: sqlite3.Connection) -> None:
    """Seed the default AILabTools provider once (idempotent).

    api_key is left EMPTY so the runtime falls back to the AILABTOOLS_API_KEY
    env var — existing deploys keep working with no admin action. The admin can
    later paste a key here to manage it from the dashboard. INSERT OR IGNORE
    preserves any admin edits across reboots.
    """
    now = _now_iso()
    conn.execute(
        """
        INSERT OR IGNORE INTO ai_providers
        (provider_key, display_name, base_url, auth_header, api_key, adapter,
         is_enabled, created_at, updated_at)
        VALUES (?, ?, ?, ?, '', 'ailabtools', 1, ?, ?)
        """,
        ("ailabtools", "AILabTools", "https://www.ailabapi.com/api",
         "ailabapi-api-key", now, now),
    )


def _ensure_ai_categories(conn: sqlite3.Connection) -> None:
    """Seed the two default display categories once (idempotent).

    Their keys are exactly ``cartoon`` / ``emotion`` so any filter whose
    ``ui_category`` is unset resolves to them via its ailab_kind. INSERT OR
    IGNORE keeps the admin's later renames / re-ordering intact.
    """
    now = _now_iso()
    defaults = [
        ("cartoon", "פילטרים מצויירים", 10),
        ("emotion", "חיוכים ורגשות", 20),
    ]
    for key, name, order in defaults:
        conn.execute(
            """
            INSERT OR IGNORE INTO ai_categories
            (category_key, display_name, sort_order, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (key, name, order, now, now),
        )


def _seed_preview_images(conn: sqlite3.Connection) -> None:
    """Load bundled preview images (server/app/seed_previews/<key>.png) into
    the DB on boot, so the filter catalogue ships WITH its artwork.

    Idempotent + non-destructive: an image is seeded for a filter only when
    (a) that filter exists, and (b) no image is stored for it yet — so an
    admin upload is never overwritten by the bundled default. preview_url is
    pointed at the public serving route the same way an upload would.
    """
    seed_dir = Path(__file__).resolve().parent / "seed_previews"
    if not seed_dir.is_dir():
        return
    now = _now_iso()
    ver = "".join(ch for ch in now if ch.isdigit())
    for path in sorted(seed_dir.glob("*.png")):
        key = path.stem
        row = conn.execute(
            "SELECT 1 FROM ai_filters WHERE filter_key = ?", (key,)
        ).fetchone()
        if row is None:
            continue
        has_img = conn.execute(
            "SELECT 1 FROM ai_filter_images WHERE filter_key = ?", (key,)
        ).fetchone()
        if has_img is not None:
            continue
        try:
            data = path.read_bytes()
        except Exception:
            continue
        if not data:
            continue
        conn.execute(
            "INSERT OR REPLACE INTO ai_filter_images "
            "(filter_key, mime, data, updated_at) VALUES (?, ?, ?, ?)",
            (key, "image/png", sqlite3.Binary(data), now),
        )
        # preview_url lives INSIDE params_json (no dedicated column) — merge it
        # in without clobbering the routing keys (ailab_kind / image_field /
        # form). We only reach here when no image was stored yet, so there is
        # no admin-set custom URL to preserve.
        frow = conn.execute(
            "SELECT params_json FROM ai_filters WHERE filter_key = ?", (key,)
        ).fetchone()
        cfg = {}
        if frow and frow["params_json"]:
            try:
                cfg = json.loads(frow["params_json"]) or {}
            except Exception:
                cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        cfg["preview_url"] = f"/ai/filter-image/{key}?v={ver}"
        conn.execute(
            "UPDATE ai_filters SET params_json = ?, updated_at = ? "
            "WHERE filter_key = ?",
            (json.dumps(cfg, ensure_ascii=False), now, key),
        )


def _heal_missing_preview_urls(conn: sqlite3.Connection) -> None:
    """Restore the ``preview_url`` pointer for any filter that HAS a stored
    image BLOB but lost the pointer in params_json.

    An earlier bug let the admin edit-form save wipe ``preview_url`` (the form
    carried no image field, so it sent an empty value that cleared it). The
    image bytes in ``ai_filter_images`` were never touched, so we just re-point
    at the serving route to make the preview reappear. Idempotent — filters
    that still have a pointer are skipped.
    """
    now = _now_iso()
    ver = "".join(ch for ch in now if ch.isdigit())
    rows = conn.execute(
        "SELECT f.filter_key AS k, f.params_json AS pj "
        "FROM ai_filters f "
        "JOIN ai_filter_images i ON i.filter_key = f.filter_key"
    ).fetchall()
    for r in rows:
        try:
            cfg = json.loads(r["pj"] or "") or {}
            if not isinstance(cfg, dict):
                cfg = {}
        except Exception:
            cfg = {}
        if str(cfg.get("preview_url") or "").strip():
            continue  # pointer intact — nothing to heal
        cfg["preview_url"] = f"/ai/filter-image/{r['k']}?v={ver}"
        conn.execute(
            "UPDATE ai_filters SET params_json = ?, updated_at = ? "
            "WHERE filter_key = ?",
            (json.dumps(cfg, ensure_ascii=False), now, r["k"]),
        )


def init_db() -> None:
    """Create (or migrate) the tables. Idempotent — safe on every boot."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with get_connection() as conn:
        # ------------------------------------------------------------------
        # Base tables — original schema (unchanged for backwards compat).
        # ------------------------------------------------------------------
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS licenses (
                serial_key   TEXT PRIMARY KEY,
                license_type TEXT NOT NULL,
                machine_id   TEXT,
                status       TEXT NOT NULL DEFAULT 'unused',
                activated_at TEXT,
                expires_at   TEXT,
                created_at   TEXT NOT NULL,
                notes        TEXT
            );

            CREATE TABLE IF NOT EXISTS trials (
                machine_id  TEXT PRIMARY KEY,
                started_at  TEXT NOT NULL,
                expires_at  TEXT NOT NULL,
                serial_key  TEXT NOT NULL
            );

            -- Tracks every machine that has EVER held a paid license
            -- (or had its binding migrated away).  start_trial consults
            -- this so a machine whose license moved to another box
            -- can't fall back to a fresh 14-day trial as if it were
            -- new.  Wiped together with the rest of the licensing
            -- history by the admin "אפס הכול" button.
            CREATE TABLE IF NOT EXISTS machine_history (
                machine_id   TEXT PRIMARY KEY,
                last_serial  TEXT,
                reason       TEXT NOT NULL,
                recorded_at  TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_licenses_machine
                ON licenses(machine_id);
            CREATE INDEX IF NOT EXISTS idx_licenses_status
                ON licenses(status);
            CREATE INDEX IF NOT EXISTS idx_licenses_type
                ON licenses(license_type);
            CREATE INDEX IF NOT EXISTS idx_licenses_created
                ON licenses(created_at);
            """
        )

        # ------------------------------------------------------------------
        # Additive migrations on licenses.
        # ------------------------------------------------------------------
        _add_column_if_missing(conn, "licenses", "customer_name",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "licenses", "customer_email",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "licenses", "customer_phone",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "licenses", "customer_first_name",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "licenses", "customer_last_name",
                               "TEXT DEFAULT ''")
        # Plan-name snapshot — the ``subscription_plans.name`` chosen
        # when the license was issued.  Surfaced in the desktop client
        # settings panel so users see "פרימיום — למשך 90 יום" instead
        # of the raw ``license_type`` enum value.
        _add_column_if_missing(conn, "licenses", "plan_name",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "licenses", "plan_days",
                               "INTEGER")
        # Hardware ID is the canonical license-binding identifier —
        # stable across network changes, reboots, Windows updates.
        # ``machine_id`` (IP) remains for diagnostics / display only.
        _add_column_if_missing(conn, "licenses", "hardware_id",
                               "TEXT DEFAULT ''")
        # Client-reported machine details (hostname + public IP as
        # observed by the client's own network stack) — so the admin
        # dashboard can show exactly what the user sees in the app.
        _add_column_if_missing(conn, "licenses", "hostname",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "licenses", "client_public_ip",
                               "TEXT DEFAULT ''")
        # Client-reported app version (e.g. "3.0.1") — the running build on
        # the user's machine, refreshed on every activate/validate so the
        # admin dashboard can see which version each key owner is on.
        _add_column_if_missing(conn, "licenses", "app_version",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "licenses", "last_validation_at",
                               "TEXT")
        _add_column_if_missing(conn, "licenses", "disabled_at",
                               "TEXT")
        _add_column_if_missing(conn, "licenses", "disabled_reason",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "licenses", "disabled_by",
                               "TEXT DEFAULT ''")
        # ----- Periodic validation bookkeeping (additive, non-breaking) -----
        _add_column_if_missing(conn, "licenses", "next_validation_due_at",
                               "TEXT")
        _add_column_if_missing(conn, "licenses", "validation_status",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "licenses", "validation_message",
                               "TEXT DEFAULT ''")
        # ----- Commercial AI filters: link a license to a stable,
        # server-side customer record that owns the credit wallet. A
        # license may be re-linked (on renewal / replacement) to an
        # existing customer so the credit balance survives. NULL until a
        # customer is assigned (lazily on first wallet use or at issue).
        _add_column_if_missing(conn, "licenses", "customer_id", "INTEGER")

        # ----- Trial table: ensure ``serial_key`` exists on legacy DBs.
        # Older deploys created ``trials`` with only (machine_id,
        # started_at, expires_at); the modern ``start_trial`` flow
        # writes ``serial_key`` too. Missing columns would crash the
        # insert and surface as a 500 to the desktop client.
        _add_column_if_missing(conn, "trials", "serial_key",
                               "TEXT DEFAULT ''")

        # ------------------------------------------------------------------
        # Additive: activations + events + indexes.
        # ------------------------------------------------------------------
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS activations (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                serial_key    TEXT NOT NULL,
                machine_id    TEXT NOT NULL,
                activated_at  TEXT NOT NULL,
                last_seen_at  TEXT,
                status        TEXT NOT NULL DEFAULT 'active',
                ip            TEXT,
                notes         TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_activations_serial
                ON activations(serial_key);
            CREATE INDEX IF NOT EXISTS idx_activations_machine
                ON activations(machine_id);
            CREATE INDEX IF NOT EXISTS idx_activations_last_seen
                ON activations(last_seen_at);

            CREATE TABLE IF NOT EXISTS events (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                serial_key TEXT,
                machine_id TEXT,
                event_type TEXT NOT NULL,
                message    TEXT,
                ip         TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_serial
                ON events(serial_key);
            CREATE INDEX IF NOT EXISTS idx_events_type
                ON events(event_type);
            CREATE INDEX IF NOT EXISTS idx_events_created
                ON events(created_at);
            """
        )

        # Additive on activations/events.
        _add_column_if_missing(conn, "activations", "user_agent",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "activations", "machine_uuid",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "events", "actor",
                               "TEXT DEFAULT ''")

        # ------------------------------------------------------------------
        # Subscription plans — user-defined plan catalogue feeding the
        # license generator UI.  Plans are simple (name + days) so an
        # admin can add "3 חודשים" / "חצי שנה" / "פרימיום" etc. at any time.
        # ------------------------------------------------------------------
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS subscription_plans (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                name        TEXT NOT NULL UNIQUE,
                days        INTEGER,
                license_type TEXT NOT NULL DEFAULT 'yearly',
                is_active   INTEGER NOT NULL DEFAULT 1,
                sort_order  INTEGER NOT NULL DEFAULT 0,
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_plans_active
                ON subscription_plans(is_active);
            CREATE INDEX IF NOT EXISTS idx_plans_sort
                ON subscription_plans(sort_order);
            """
        )

        # Additive migration: free-text custom type label for plans.
        _add_column_if_missing(
            conn, "subscription_plans", "custom_type", "TEXT DEFAULT ''",
        )

        # Additive migration: system-plan flag.  System plans cannot be
        # deleted or renamed through the admin UI — they are reserved
        # for fixed app flows (e.g. the "תוכנית ניסיון" row that the
        # desktop client activates via the "התחל תוכנית נסיון" button).
        _add_column_if_missing(
            conn, "subscription_plans", "is_system", "INTEGER NOT NULL DEFAULT 0",
        )

        # Additive migration: price in ILS (used by the public website
        # checkout to render prices next to each plan).
        _add_column_if_missing(
            conn, "subscription_plans", "price_ils", "REAL NOT NULL DEFAULT 0",
        )

        # Seed the default catalogue on first run.  Admins can edit
        # or delete these later through the /admin/plans page.
        row = conn.execute("SELECT COUNT(*) AS c FROM subscription_plans").fetchone()
        if (row["c"] if row else 0) == 0:
            _seed_default_plans(conn)
        else:
            # One-shot migration for older databases: rename the legacy
            # "ניסיון" plan to "תוכנית ניסיון" and mark it as system so
            # it becomes the canonical trial plan.  If the admin had
            # already renamed / deleted it, we simply re-insert the row
            # (IGNORE on conflict) and flag it as system.
            try:
                conn.execute(
                    "UPDATE subscription_plans "
                    "SET name = 'תוכנית ניסיון', is_system = 1 "
                    "WHERE name = 'ניסיון'"
                )
                # Guarantee the row exists even on DBs where admins
                # renamed/deleted it — recreate with default values.
                row = conn.execute(
                    "SELECT id FROM subscription_plans WHERE is_system = 1"
                ).fetchone()
                if row is None:
                    now = _now_iso()
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO subscription_plans
                        (name, days, license_type, is_active, sort_order,
                         created_at, updated_at, is_system)
                        VALUES ('תוכנית ניסיון', 14, 'trial_14_days', 1, 10, ?, ?, 1)
                        """,
                        (now, now),
                    )
            except Exception:
                pass

        # Additive migration — guarantee the three website-card plans
        # (חודשי 30d / שנתי 365d / שנתיים 730d) exist, are active, and carry
        # the canonical price on every boot. The purchase site treats these
        # prices as the source of truth, so price_ils is force-synced to the
        # hardcoded PLANS object in ``server/site/index.html`` (admins manage
        # OTHER plans freely). Keep these values in sync with that file.
        try:
            now = _now_iso()
            for _name, _days, _price, _sort in (
                ("חודשי",  30,  39.0,  20),
                ("שנתי",   365, 399.0, 50),
                ("שנתיים", 730, 599.0, 55),
            ):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO subscription_plans
                    (name, days, license_type, price_ils, is_active, sort_order,
                     created_at, updated_at, is_system)
                    VALUES (?, ?, 'yearly', ?, 1, ?, ?, ?, 0)
                    """,
                    (_name, _days, _price, _sort, now, now),
                )
                # Force canonical price + re-activate (site is authoritative),
                # regardless of any earlier admin edit / hide.
                conn.execute(
                    """
                    UPDATE subscription_plans
                       SET price_ils = ?, is_active = 1, updated_at = ?
                     WHERE name = ? AND license_type = 'yearly'
                    """,
                    (_price, now, _name),
                )
            # Retire the legacy "5 שנים" (1825-day) card — replaced by שנתיים.
            conn.execute(
                """
                UPDATE subscription_plans
                   SET is_active = 0, updated_at = ?
                 WHERE name = '5 שנים' AND days = 1825
                """,
                (now,),
            )
        except Exception:
            pass

        # ------------------------------------------------------------------
        # Orders — one row per checkout attempt originating from the
        # public website (``site/``).  The payment webhook updates the
        # row as the transaction progresses (pending → paid / failed /
        # refunded) and links the issued license back via
        # ``license_serial``.  ``provider_txn_id`` is UNIQUE to
        # guarantee idempotency when a webhook fires more than once.
        # ------------------------------------------------------------------
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                provider        TEXT NOT NULL DEFAULT 'unknown',
                provider_txn_id TEXT,
                amount_cents    INTEGER NOT NULL DEFAULT 0,
                currency        TEXT NOT NULL DEFAULT 'ILS',
                plan_key        TEXT NOT NULL DEFAULT '',
                customer_name   TEXT NOT NULL DEFAULT '',
                customer_email  TEXT NOT NULL DEFAULT '',
                customer_phone  TEXT NOT NULL DEFAULT '',
                license_id      INTEGER,
                license_serial  TEXT,
                status          TEXT NOT NULL DEFAULT 'pending',
                created_at      TEXT NOT NULL,
                paid_at         TEXT,
                failed_at       TEXT,
                failure_reason  TEXT,
                raw_payload     TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_provider_txn
                ON orders(provider, provider_txn_id)
                WHERE provider_txn_id IS NOT NULL AND provider_txn_id != '';
            CREATE INDEX IF NOT EXISTS idx_orders_status
                ON orders(status);
            CREATE INDEX IF NOT EXISTS idx_orders_email
                ON orders(customer_email);
            CREATE INDEX IF NOT EXISTS idx_orders_created
                ON orders(created_at DESC);
            """
        )

        # ------------------------------------------------------------------
        # Trial leads — captured from the desktop "התחל תוכנית נסיון"
        # dialog.  Every click creates a row here so the admin can see
        # who requested a trial, even before the client follows up.
        # A row exists per (machine_id, serial_key) pair so re-clicks
        # (the trial limit was removed) create additional rows instead
        # of overwriting the first one — the admin keeps the full
        # history.
        # ------------------------------------------------------------------
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS trial_leads (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                machine_id  TEXT NOT NULL,
                serial_key  TEXT,
                name        TEXT NOT NULL DEFAULT '',
                phone       TEXT NOT NULL DEFAULT '',
                ip          TEXT NOT NULL DEFAULT '',
                user_agent  TEXT NOT NULL DEFAULT '',
                created_at  TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_trial_leads_created
                ON trial_leads(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_trial_leads_machine
                ON trial_leads(machine_id);
            """
        )

        # ------------------------------------------------------------------
        # NEW admin auth tables.
        # ------------------------------------------------------------------
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS admin_users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                created_at    TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS admin_sessions (
                token       TEXT PRIMARY KEY,
                username    TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                expires_at  TEXT NOT NULL,
                ip          TEXT,
                user_agent  TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_admin_sessions_expires
                ON admin_sessions(expires_at);
            """
        )

        # ------------------------------------------------------------------
        # Generic key/value config table — holds server-wide settings such
        # as the latest published app version (used by the desktop client's
        # "בדוק עדכונים" check).
        # ------------------------------------------------------------------
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS config (
                key        TEXT PRIMARY KEY,
                value      TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            -- Per-installer download counter (how many times each setup file
            -- was downloaded from /site/downloads/). Shown on the admin
            -- dashboard. Counts start from when this feature shipped;
            -- downloads before that are not retroactively known.
            CREATE TABLE IF NOT EXISTS download_counts (
                filename      TEXT PRIMARY KEY,
                count         INTEGER NOT NULL DEFAULT 0,
                last_download TEXT
            );
            """
        )

        # ==================================================================
        # Commercial AI filters (AILabTools) — credit wallet + metering.
        # All additive; money stored as INTEGER agorot (never float).
        # ==================================================================
        conn.executescript(
            """
            -- Stable, server-side customer identity that owns the wallet.
            -- NOT derived from client-sent email/phone; assigned by the
            -- server and linked to one or more license serials.
            CREATE TABLE IF NOT EXISTS customers (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                public_id   TEXT UNIQUE NOT NULL,
                label       TEXT NOT NULL DEFAULT '',
                email       TEXT NOT NULL DEFAULT '',
                phone       TEXT NOT NULL DEFAULT '',
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_customers_email
                ON customers(email);

            -- One wallet per customer. Balance can never go negative
            -- (enforced here AND in the service layer).
            CREATE TABLE IF NOT EXISTS wallets (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_id    INTEGER NOT NULL UNIQUE,
                balance_agorot INTEGER NOT NULL DEFAULT 0
                               CHECK (balance_agorot >= 0),
                created_at     TEXT NOT NULL,
                updated_at     TEXT NOT NULL,
                FOREIGN KEY (customer_id) REFERENCES customers(id)
            );
            CREATE INDEX IF NOT EXISTS idx_wallets_customer
                ON wallets(customer_id);

            -- Append-only money ledger. amount_agorot is SIGNED:
            -- +topup / +refund / -charge; adjust can be either.
            -- balance_after is the wallet balance right after this entry.
            -- idempotency_key (when present) is UNIQUE so a retried
            -- charge/topup cannot be applied twice.
            CREATE TABLE IF NOT EXISTS credit_ledger (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                wallet_id       INTEGER NOT NULL,
                customer_id     INTEGER NOT NULL,
                entry_type      TEXT NOT NULL,
                amount_agorot   INTEGER NOT NULL,
                balance_after   INTEGER NOT NULL,
                reason          TEXT NOT NULL DEFAULT '',
                actor           TEXT NOT NULL DEFAULT '',
                ai_request_id   INTEGER,
                idempotency_key TEXT,
                created_at      TEXT NOT NULL,
                FOREIGN KEY (wallet_id) REFERENCES wallets(id),
                FOREIGN KEY (customer_id) REFERENCES customers(id)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_idem
                ON credit_ledger(idempotency_key)
                WHERE idempotency_key IS NOT NULL AND idempotency_key != '';
            CREATE INDEX IF NOT EXISTS idx_ledger_wallet
                ON credit_ledger(wallet_id);
            CREATE INDEX IF NOT EXISTS idx_ledger_customer
                ON credit_ledger(customer_id);
            CREATE INDEX IF NOT EXISTS idx_ledger_created
                ON credit_ledger(created_at DESC);

            -- Admin-editable catalogue of sellable cloud filters.
            CREATE TABLE IF NOT EXISTS ai_filters (
                filter_key          TEXT PRIMARY KEY,
                display_name        TEXT NOT NULL,
                provider            TEXT NOT NULL DEFAULT 'ailabtools',
                provider_path       TEXT NOT NULL DEFAULT '',
                result_kind         TEXT NOT NULL DEFAULT 'image_url',
                provider_credits    INTEGER NOT NULL DEFAULT 0,
                sale_price_agorot   INTEGER NOT NULL DEFAULT 0,
                cost_ceiling_agorot INTEGER NOT NULL DEFAULT 0,
                params_json         TEXT NOT NULL DEFAULT '',
                is_enabled          INTEGER NOT NULL DEFAULT 1,
                sort_order          INTEGER NOT NULL DEFAULT 0,
                created_at          TEXT NOT NULL,
                updated_at          TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_ai_filters_enabled
                ON ai_filters(is_enabled);

            -- Admin-managed DISPLAY categories ("מגירות") shown in the app's
            -- AI tab. A filter is assigned to a category by storing this
            -- category_key in its params_json["ui_category"]; renaming a
            -- category changes only display_name here, so every assigned
            -- filter follows without edits. Separate from provider routing.
            CREATE TABLE IF NOT EXISTS ai_categories (
                category_key  TEXT PRIMARY KEY,
                display_name  TEXT NOT NULL,
                sort_order    INTEGER NOT NULL DEFAULT 0,
                created_at    TEXT NOT NULL,
                updated_at    TEXT NOT NULL
            );

            -- Admin-managed AI PROVIDERS. A filter's ``provider`` column points
            -- here; the request is built at runtime from base_url + auth_header
            -- + api_key (+ the filter's provider_path/params). ``adapter`` picks
            -- the request-builder strategy: 'ailabtools' is the generic
            -- multipart-REST adapter (image multipart + header auth +
            -- image_url/base64 response) that fits most vendors; 'mock' for dev.
            -- Adding a vendor with that shape is a NEW ROW — no code, no client
            -- update. The api_key is a secret: masked in admin, never sent to
            -- the client, never logged. Empty api_key falls back to env.
            CREATE TABLE IF NOT EXISTS ai_providers (
                provider_key  TEXT PRIMARY KEY,
                display_name  TEXT NOT NULL,
                base_url      TEXT NOT NULL DEFAULT '',
                auth_header   TEXT NOT NULL DEFAULT 'ailabapi-api-key',
                api_key       TEXT NOT NULL DEFAULT '',
                adapter       TEXT NOT NULL DEFAULT 'ailabtools',
                is_enabled    INTEGER NOT NULL DEFAULT 1,
                created_at    TEXT NOT NULL,
                updated_at    TEXT NOT NULL
            );

            -- Preview images uploaded from the admin dashboard. Stored IN THE
            -- DB (not on disk) so they survive Railway redeploys, which wipe
            -- the container filesystem but keep the mounted DB volume. Served
            -- publicly at /ai/filter-image/<key> for both admin and the app.
            CREATE TABLE IF NOT EXISTS ai_filter_images (
                filter_key  TEXT PRIMARY KEY,
                mime        TEXT NOT NULL DEFAULT 'image/jpeg',
                data        BLOB NOT NULL,
                updated_at  TEXT NOT NULL
            );

            -- One row per AI generation attempt (metering + history).
            -- idempotency_key is UNIQUE: a client retry with the same key
            -- reuses this row instead of charging / calling twice.
            CREATE TABLE IF NOT EXISTS ai_requests (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_id         INTEGER NOT NULL,
                wallet_id           INTEGER NOT NULL,
                license_serial      TEXT NOT NULL DEFAULT '',
                machine_uuid        TEXT NOT NULL DEFAULT '',
                filter_key          TEXT NOT NULL,
                provider            TEXT NOT NULL DEFAULT 'ailabtools',
                provider_request_id TEXT NOT NULL DEFAULT '',
                provider_log_id     TEXT NOT NULL DEFAULT '',
                status              TEXT NOT NULL DEFAULT 'pending',
                sale_price_agorot   INTEGER NOT NULL DEFAULT 0,
                provider_credits    INTEGER NOT NULL DEFAULT 0,
                idempotency_key     TEXT NOT NULL,
                error_code          TEXT NOT NULL DEFAULT '',
                error_detail        TEXT NOT NULL DEFAULT '',
                created_at          TEXT NOT NULL,
                finished_at         TEXT,
                FOREIGN KEY (customer_id) REFERENCES customers(id),
                FOREIGN KEY (wallet_id) REFERENCES wallets(id)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_requests_idem
                ON ai_requests(idempotency_key);
            CREATE INDEX IF NOT EXISTS idx_ai_requests_customer
                ON ai_requests(customer_id);
            CREATE INDEX IF NOT EXISTS idx_ai_requests_status
                ON ai_requests(status);
            CREATE INDEX IF NOT EXISTS idx_ai_requests_created
                ON ai_requests(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_ai_requests_filter
                ON ai_requests(filter_key);
            """
        )

        # Additive migration: frozen credit balance.  When a license is
        # disabled / expired the wallet's spendable balance is swept to 0
        # and parked here (never spendable, never lost).  An admin can
        # later restore it back to balance_agorot via the license page.
        # Runs AFTER the wallets table is created above.
        _add_column_if_missing(
            conn, "wallets", "frozen_agorot", "INTEGER NOT NULL DEFAULT 0",
        )

        # Install / refresh the real AILabTools catalogue every boot. This is
        # idempotent: new filters are added, unused placeholders removed, and
        # existing rows (with their admin-set prices/enabled) are preserved.
        _ensure_ailab_catalog(conn)

        # Seed the two default display categories (keys match ailab_kind so
        # filters with no explicit ui_category fall into them automatically).
        # INSERT OR IGNORE → admin renames/order are never overwritten.
        _ensure_ai_categories(conn)

        # Seed the default AILabTools provider (api_key empty → env fallback).
        _ensure_ai_providers(conn)

        # Seed bundled preview images for filters that don't have one yet
        # (admin uploads always win). Runs after the catalogue so the filter
        # rows exist.
        _seed_preview_images(conn)

        # Repair any filter whose preview_url pointer was wiped by the old
        # edit-form bug while its image BLOB is still present. Idempotent.
        _heal_missing_preview_urls(conn)

        # ------------------------------------------------------------------
        # Seed a default admin user if the table is empty.
        # ------------------------------------------------------------------
        row = conn.execute("SELECT COUNT(*) AS c FROM admin_users").fetchone()
        if (row["c"] if row else 0) == 0:
            username = (os.environ.get("ADMIN_USERNAME")
                        or _cfg.ADMIN_USERNAME or "").strip()
            password = (os.environ.get("ADMIN_PASSWORD")
                        or _cfg.ADMIN_PASSWORD or "")
            if not username or not password:
                raise RuntimeError(
                    "Cannot seed admin_users: ADMIN_USERNAME and "
                    "ADMIN_PASSWORD must be set via environment variables "
                    "or server/.env before first boot."
                )
            conn.execute(
                """
                INSERT INTO admin_users (username, password_hash, created_at)
                VALUES (?, ?, ?)
                """,
                (username, _hash_password(password), _now_iso()),
            )
