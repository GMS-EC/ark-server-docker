"""Motor de persistencia SQLite WAL y cifrado enc1$ (solo stdlib)."""

import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

logger = logging.getLogger("arkmanager.database")

ENC_PREFIX = "enc1$"

MIGRATION_FLAG_KEY = "json_migration_v1_done"
MIGRATION_PROGRESS_KEY = "json_migration_v1_progress"

_PANEL_SECRET_KEYS: Tuple[str, ...] = (
    "secret_key",
    "server_password",
    "admin_ark_password",
    "discord_webhook_url",
)

_INSTANCE_SECRET_KEYS: Tuple[str, ...] = (
    "rcon_password",
    "server_password",
)

EXPECTED_TABLES: Tuple[str, ...] = (
    "instances",
    "kv_meta",
    "tasks",
    "activity_logs",
    "webhooks",
    "players",
    "revoked_tokens",
    "instance_alerts",
    "roles",
    "users",
    "instance_members",
    "notification_logs",
    "user_sessions",
    "user_passkeys",
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_default_secret_key() -> str:
    try:
        from app.config import settings
        return str(getattr(settings, "secret_key", "") or "")
    except Exception:
        return os.getenv("SECRET_KEY", "")


def _get_default_db_path() -> Path:
    try:
        from app.config import settings
        return Path(settings.db_path).resolve()
    except Exception:
        env_db = os.getenv("ARK_DB_PATH", "").strip()
        if env_db:
            return Path(env_db).expanduser().resolve()
        return (Path(__file__).resolve().parent.parent.parent / "data" / ".ark_state" / "arkmanager.db").resolve()


def _derive_enc_keys(secret_key: str) -> Tuple[bytes, bytes]:
    """Derives domain-separated encryption and MAC keys from SECRET_KEY."""
    base = secret_key.encode("utf-8")
    enc_key = hashlib.sha256(b"arkmanager:db-enc:v1:" + base).digest()
    mac_key = hashlib.sha256(b"arkmanager:db-mac:v1:" + base).digest()
    return enc_key, mac_key


def encrypt_secret(plain: str, secret_key: Optional[str] = None) -> str:
    """Cifra un texto con formato enc1$ (HMAC-SHA256-CTR + Encrypt-then-MAC). Idempotente."""
    val = str(plain or "")
    if not val:
        return ""
    if val.startswith(ENC_PREFIX):
        return val
    key = secret_key if secret_key is not None else _get_default_secret_key()
    if not key:
        raise ValueError("SECRET_KEY is required to encrypt secrets.")

    enc_key, mac_key = _derive_enc_keys(key)
    nonce = secrets.token_bytes(16)
    pt = val.encode("utf-8")
    ct = bytearray(len(pt))
    counter = 0
    offset = 0
    while offset < len(pt):
        block = hmac.new(enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        take = min(len(block), len(pt) - offset)
        for i in range(take):
            ct[offset + i] = pt[offset + i] ^ block[i]
        offset += take
        counter += 1
    ct_bytes = bytes(ct)
    tag = hmac.new(mac_key, b"enc1:" + nonce + ct_bytes, hashlib.sha256).hexdigest()
    return f"{ENC_PREFIX}{nonce.hex()}${ct_bytes.hex()}${tag}"


def decrypt_secret(stored: str, secret_key: Optional[str] = None) -> str:
    """
    Decrypts an enc1$ secret using SECRET_KEY.
    Returns '' if MAC verification fails (wrong key or tampered data).
    Plaintext values without the 'enc1$' prefix are returned as-is.
    """
    val = str(stored or "")
    if not val:
        return ""
    if not val.startswith(ENC_PREFIX):
        return val
    key = secret_key if secret_key is not None else _get_default_secret_key()
    if not key:
        return ""
    try:
        parts = val.split("$")
        if len(parts) != 4 or parts[0] != "enc1":
            return ""
        nonce = bytes.fromhex(parts[1])
        ct_bytes = bytes.fromhex(parts[2])
        tag = parts[3]
        enc_key, mac_key = _derive_enc_keys(key)
        expected_tag = hmac.new(mac_key, b"enc1:" + nonce + ct_bytes, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(tag, expected_tag):
            logger.warning("[Database] Secret decryption MAC mismatch.")
            return ""
        pt = bytearray(len(ct_bytes))
        counter = 0
        offset = 0
        while offset < len(ct_bytes):
            block = hmac.new(enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
            take = min(len(block), len(ct_bytes) - offset)
            for i in range(take):
                pt[offset + i] = ct_bytes[offset + i] ^ block[i]
            offset += take
            counter += 1
        return bytes(pt).decode("utf-8")
    except Exception:
        logger.warning("[Database] Failed to decrypt secret.")
        return ""


class ArkDatabase:
    """Thread-safe SQLite WAL persistence layer for ARK Server Manager."""

    def __init__(
        self,
        db_path: Optional[Path] = None,
        secret_key: Optional[str] = None,
        auto_init: bool = True,
        persistent_connections: bool = False,
    ):
        self._write_lock = threading.RLock()
        self._lock = self._write_lock  # Compatibilidad hacia atrás
        self._conn_lock = threading.Lock()
        self._all_conns: Set[sqlite3.Connection] = set()
        self._local = threading.local()
        self._generation: int = 0
        self._persistent_connections: bool = bool(persistent_connections)
        self._db_path: Path = Path(db_path).resolve() if db_path else _get_default_db_path()
        self._secret_key_override: Optional[str] = secret_key
        self._initialized_val: bool = False
        if auto_init:
            self.init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @db_path.setter
    def db_path(self, value: Path) -> None:
        new_path = Path(value).resolve()
        if getattr(self, "_db_path", None) != new_path:
            if hasattr(self, "_conn_lock"):
                self.close()
            self._db_path = new_path

    @property
    def _initialized(self) -> bool:
        return self._initialized_val

    @_initialized.setter
    def _initialized(self, value: bool) -> None:
        val = bool(value)
        if not val and getattr(self, "_initialized_val", False) and hasattr(self, "_conn_lock"):
            self.close()
        self._initialized_val = val

    def _get_secret_key(self) -> str:
        if self._secret_key_override is not None:
            return self._secret_key_override
        return _get_default_secret_key()

    def encrypt_value(self, plain: str) -> str:
        return encrypt_secret(plain, secret_key=self._get_secret_key())

    def decrypt_value(self, stored: str) -> str:
        return decrypt_secret(stored, secret_key=self._get_secret_key())

    def close(self) -> None:
        """Cierra limpiamente todas las conexiones SQLite abiertas (clave en Windows para borrar el archivo)."""
        with self._write_lock:
            with self._conn_lock:
                self._generation += 1
                conns = list(self._all_conns)
                self._all_conns.clear()
            try:
                self._local.conn = None
                self._local.gen = -1
                self._local.db_path = None
            except Exception:
                pass
            for conn in conns:
                try:
                    conn.close()
                except Exception:
                    pass

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def rebind(self, new_path: Path, secret_key: Optional[str] = None) -> None:
        """Rebinds the database to a new file path (primarily for isolated tests)."""
        with self._write_lock:
            self.close()
            self._db_path = Path(new_path).resolve()
            if secret_key is not None:
                self._secret_key_override = secret_key
            self._initialized_val = False
            self.init_schema()

    def _raw_connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _get_thread_conn(self) -> sqlite3.Connection:
        """Devuelve la conexión persistente thread-local, abriéndola y aplicando PRAGMAs una sola vez por hilo."""
        cur_path = self._db_path
        cur_gen = self._generation
        conn = getattr(self._local, "conn", None)
        if (
            conn is not None
            and getattr(self._local, "gen", -1) == cur_gen
            and getattr(self._local, "db_path", None) == cur_path
        ):
            return conn

        new_conn = self._raw_connect()
        with self._conn_lock:
            if self._generation != cur_gen or self._db_path != cur_path:
                try:
                    new_conn.close()
                except Exception:
                    pass
                cur_gen = self._generation
                cur_path = self._db_path
                new_conn = self._raw_connect()
            self._all_conns.add(new_conn)
        self._local.conn = new_conn
        self._local.gen = cur_gen
        self._local.db_path = cur_path
        return new_conn

    @contextmanager
    def _connection(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        if write:
            with self._write_lock:
                if not self._initialized_val:
                    self.init_schema()
                if self._persistent_connections:
                    conn = self._get_thread_conn()
                    try:
                        yield conn
                        conn.commit()
                    except Exception:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        raise
                else:
                    conn = self._raw_connect()
                    try:
                        yield conn
                        conn.commit()
                    except Exception:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        raise
                    finally:
                        conn.close()
        else:
            if not self._initialized_val:
                with self._write_lock:
                    if not self._initialized_val:
                        self.init_schema()
            if self._persistent_connections:
                conn = self._get_thread_conn()
                yield conn
            else:
                conn = self._raw_connect()
                try:
                    yield conn
                finally:
                    conn.close()

    def init_schema(self) -> None:
        with self._write_lock:
            conn = self._get_thread_conn() if self._persistent_connections else self._raw_connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS instances (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        map_name TEXT NOT NULL DEFAULT 'TheIsland',
                        alt_save_dir TEXT NOT NULL DEFAULT '',
                        server_port INTEGER NOT NULL DEFAULT 7777,
                        query_port INTEGER NOT NULL DEFAULT 27015,
                        rcon_port INTEGER NOT NULL DEFAULT 27020,
                        max_players INTEGER NOT NULL DEFAULT 20,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        config_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS kv_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS tasks (
                        id TEXT NOT NULL,
                        instance_id TEXT NOT NULL DEFAULT 'main'
                            REFERENCES instances(id) ON DELETE CASCADE,
                        name TEXT NOT NULL,
                        action TEXT NOT NULL,
                        command TEXT NOT NULL DEFAULT '',
                        pre_command TEXT NOT NULL DEFAULT '',
                        pre_command_delay_seconds INTEGER NOT NULL DEFAULT 0,
                        post_command TEXT NOT NULL DEFAULT '',
                        schedule_type TEXT NOT NULL DEFAULT 'interval',
                        cron_expression TEXT NOT NULL DEFAULT '',
                        interval_minutes INTEGER NOT NULL DEFAULT 0,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        config_json TEXT NOT NULL DEFAULT '{}',
                        last_run TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (instance_id, id)
                    );
                    CREATE INDEX IF NOT EXISTS idx_tasks_instance_enabled
                        ON tasks(instance_id, enabled);

                    CREATE TABLE IF NOT EXISTS activity_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        instance_id TEXT NOT NULL DEFAULT 'main',
                        timestamp TEXT NOT NULL,
                        iso TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        category TEXT NOT NULL,
                        action TEXT NOT NULL DEFAULT '',
                        message TEXT NOT NULL DEFAULT '',
                        user TEXT NOT NULL DEFAULT 'Sistema',
                        level TEXT NOT NULL DEFAULT 'info'
                    );
                    CREATE INDEX IF NOT EXISTS idx_activity_inst_created
                        ON activity_logs(instance_id, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_activity_category
                        ON activity_logs(instance_id, category, created_at DESC);

                    CREATE TABLE IF NOT EXISTS webhooks (
                        instance_id TEXT PRIMARY KEY
                            REFERENCES instances(id) ON DELETE CASCADE,
                        url_enc TEXT NOT NULL DEFAULT '',
                        enabled INTEGER NOT NULL DEFAULT 0,
                        language TEXT NOT NULL DEFAULT 'es',
                        events_json TEXT NOT NULL DEFAULT '{}',
                        config_json TEXT NOT NULL DEFAULT '{}',
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS players (
                        instance_id TEXT NOT NULL DEFAULT 'main'
                            REFERENCES instances(id) ON DELETE CASCADE,
                        steam_id TEXT NOT NULL,
                        name TEXT NOT NULL DEFAULT '',
                        tribe_name TEXT NOT NULL DEFAULT '',
                        first_seen TEXT NOT NULL DEFAULT '',
                        last_seen TEXT NOT NULL DEFAULT '',
                        last_timestamp REAL NOT NULL DEFAULT 0,
                        playtime_seconds INTEGER NOT NULL DEFAULT 0,
                        data_json TEXT NOT NULL DEFAULT '{}',
                        PRIMARY KEY (instance_id, steam_id)
                    );
                    CREATE INDEX IF NOT EXISTS idx_players_inst_last_seen
                        ON players(instance_id, last_timestamp DESC);

                    CREATE TABLE IF NOT EXISTS revoked_tokens (
                        token_hash TEXT PRIMARY KEY,
                        expires_at REAL NOT NULL,
                        created_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_revoked_tokens_expires
                        ON revoked_tokens(expires_at);

                    CREATE TABLE IF NOT EXISTS instance_alerts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        instance_id TEXT NOT NULL DEFAULT 'main',
                        alert_type TEXT NOT NULL,
                        severity TEXT NOT NULL DEFAULT 'warning',
                        title TEXT NOT NULL,
                        message TEXT NOT NULL,
                        dismissed INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        dismissed_at TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS idx_instance_alerts_active
                        ON instance_alerts(instance_id, dismissed, id DESC);

                    CREATE TABLE IF NOT EXISTS roles (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL UNIQUE,
                        description TEXT NOT NULL DEFAULT '',
                        permissions_json TEXT NOT NULL DEFAULT '[]',
                        is_system INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS users (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                        display_name TEXT NOT NULL DEFAULT '',
                        password_hash TEXT NOT NULL,
                        role_id TEXT NOT NULL
                            REFERENCES roles(id) ON DELETE RESTRICT,
                        is_owner INTEGER NOT NULL DEFAULT 0,
                        is_active INTEGER NOT NULL DEFAULT 1,
                        token_version INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        last_login_at TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS idx_users_role_id
                        ON users(role_id);
                    CREATE INDEX IF NOT EXISTS idx_users_active_owner
                        ON users(is_active, is_owner);

                    CREATE TABLE IF NOT EXISTS instance_members (
                        user_id INTEGER NOT NULL
                            REFERENCES users(id) ON DELETE CASCADE,
                        instance_id TEXT NOT NULL,
                        role_id TEXT
                            REFERENCES roles(id) ON DELETE RESTRICT,
                        permissions_override_json TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (user_id, instance_id)
                    );
                    CREATE INDEX IF NOT EXISTS idx_instance_members_instance
                        ON instance_members(instance_id, user_id);
                    CREATE INDEX IF NOT EXISTS idx_instance_members_role
                        ON instance_members(role_id);

                    CREATE TABLE IF NOT EXISTS notification_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        channel TEXT NOT NULL,
                        recipient TEXT NOT NULL DEFAULT '',
                        subject TEXT NOT NULL DEFAULT '',
                        message TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'sent',
                        error TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_notification_logs_created
                        ON notification_logs(id DESC);

                    CREATE TABLE IF NOT EXISTS user_sessions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL
                            REFERENCES users(id) ON DELETE CASCADE,
                        token_hash TEXT NOT NULL UNIQUE,
                        method TEXT NOT NULL DEFAULT 'password',
                        ip_address TEXT NOT NULL DEFAULT '',
                        user_agent TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        last_seen_at TEXT NOT NULL,
                        revoked INTEGER NOT NULL DEFAULT 0,
                        revoked_at TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS idx_user_sessions_user
                        ON user_sessions(user_id, id DESC);
                    CREATE INDEX IF NOT EXISTS idx_user_sessions_hash
                        ON user_sessions(token_hash);

                    CREATE TABLE IF NOT EXISTS user_passkeys (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL
                            REFERENCES users(id) ON DELETE CASCADE,
                        credential_id TEXT NOT NULL UNIQUE,
                        public_key_b64 TEXT NOT NULL,
                        sign_count INTEGER NOT NULL DEFAULT 0,
                        name TEXT NOT NULL DEFAULT 'Passkey',
                        transports_json TEXT NOT NULL DEFAULT '[]',
                        created_at TEXT NOT NULL,
                        last_used_at TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS idx_user_passkeys_user
                        ON user_passkeys(user_id, id DESC);
                    """
                )
                # Migración aditiva idempotente para columnas de perfil y 2FA en `users`
                existing_user_cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(users)").fetchall()
                }
                user_extra_cols = (
                    ("email", "TEXT NOT NULL DEFAULT ''"),
                    ("contact", "TEXT NOT NULL DEFAULT ''"),
                    ("totp_secret_enc", "TEXT NOT NULL DEFAULT ''"),
                    ("totp_enabled", "INTEGER NOT NULL DEFAULT 0"),
                    ("totp_last_step", "INTEGER NOT NULL DEFAULT 0"),
                    ("backup_codes_json", "TEXT NOT NULL DEFAULT '[]'"),
                )
                for col_name, col_def in user_extra_cols:
                    if col_name not in existing_user_cols:
                        conn.execute(f"ALTER TABLE users ADD COLUMN {col_name} {col_def}")
                conn.commit()
                self._initialized_val = True
            except Exception:
                conn.rollback()
                raise
            finally:
                if not self._persistent_connections:
                    conn.close()

    # Diagnostics & WAL-safe Backup
    def get_journal_mode(self) -> str:
        with self._connection(write=False) as conn:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else ""

    def list_tables(self) -> List[str]:
        with self._connection(write=False) as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            return [str(r["name"]) for r in rows]

    def check_integrity(self) -> str:
        with self._connection(write=False) as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            return str(row[0]).lower() if row else ""

    def create_backup_file(self, dest_path: Path) -> Path:
        """Creates a consistent WAL-safe SQLite backup using sqlite3.Connection.backup()."""
        dest = Path(dest_path).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._write_lock:
            if not self._initialized_val:
                self.init_schema()
            src_conn = self._get_thread_conn() if self._persistent_connections else self._raw_connect()
            dst_conn = sqlite3.connect(str(dest), timeout=10.0)
            try:
                src_conn.backup(dst_conn)
                dst_conn.commit()
            finally:
                dst_conn.close()
                if not self._persistent_connections:
                    src_conn.close()
        return dest

    # kv_meta (plain, JSON, and enc1$ encrypted)
    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._connection(write=False) as conn:
            row = conn.execute("SELECT value FROM kv_meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        now = _now_iso()
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO kv_meta(key, value, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, str(value), now),
            )

    def delete_meta(self, key: str) -> bool:
        with self._connection(write=True) as conn:
            cur = conn.execute("DELETE FROM kv_meta WHERE key = ?", (key,))
            return int(cur.rowcount or 0) > 0

    def set_meta_json(self, key: str, payload: Any) -> None:
        self.set_meta(key, json.dumps(payload, ensure_ascii=False))

    def get_meta_json(self, key: str, default: Any = None) -> Any:
        raw = self.get_meta(key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except Exception:
            return default

    def set_meta_secret(self, key: str, plain: str) -> None:
        encrypted = self.encrypt_value(plain) if plain else ""
        self.set_meta(key, encrypted)

    def get_meta_secret(self, key: str, default: str = "") -> str:
        raw = self.get_meta(key)
        if not raw:
            return default
        decrypted = self.decrypt_value(raw)
        return decrypted if decrypted != "" else default

    # instances
    def upsert_instance(
        self,
        instance_id: str,
        name: str,
        map_name: str = "TheIsland",
        alt_save_dir: str = "",
        server_port: int = 7777,
        query_port: int = 27015,
        rcon_port: int = 27020,
        max_players: int = 20,
        enabled: bool = True,
        config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        iid = str(instance_id).strip()
        now = _now_iso()
        cfg_json = json.dumps(config or {}, ensure_ascii=False)
        with self._connection(write=True) as conn:
            existing = conn.execute("SELECT created_at FROM instances WHERE id = ?", (iid,)).fetchone()
            created_at = str(existing["created_at"]) if existing else now
            conn.execute(
                """
                INSERT INTO instances (
                    id, name, map_name, alt_save_dir, server_port, query_port,
                    rcon_port, max_players, enabled, config_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    map_name = excluded.map_name,
                    alt_save_dir = excluded.alt_save_dir,
                    server_port = excluded.server_port,
                    query_port = excluded.query_port,
                    rcon_port = excluded.rcon_port,
                    max_players = excluded.max_players,
                    enabled = excluded.enabled,
                    config_json = excluded.config_json,
                    updated_at = excluded.updated_at
                """,
                (
                    iid,
                    str(name),
                    str(map_name),
                    str(alt_save_dir),
                    int(server_port),
                    int(query_port),
                    int(rcon_port),
                    int(max_players),
                    1 if enabled else 0,
                    cfg_json,
                    created_at,
                    now,
                ),
            )
        return self.get_instance(iid) or {}

    def get_instance(self, instance_id: str) -> Optional[Dict[str, Any]]:
        with self._connection(write=False) as conn:
            row = conn.execute("SELECT * FROM instances WHERE id = ?", (str(instance_id),)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["enabled"] = bool(d.get("enabled", 1))
            try:
                d["config"] = json.loads(d.get("config_json") or "{}")
            except Exception:
                d["config"] = {}
            return d

    def list_instances(self) -> List[Dict[str, Any]]:
        with self._connection(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM instances ORDER BY (id = 'main') DESC, created_at ASC"
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["enabled"] = bool(d.get("enabled", 1))
                try:
                    d["config"] = json.loads(d.get("config_json") or "{}")
                except Exception:
                    d["config"] = {}
                out.append(d)
            return out

    def delete_instance(self, instance_id: str) -> bool:
        with self._connection(write=True) as conn:
            cur = conn.execute("DELETE FROM instances WHERE id = ?", (str(instance_id),))
            return int(cur.rowcount or 0) > 0

    # tasks
    def upsert_task(self, instance_id: str, task: Dict[str, Any]) -> Dict[str, Any]:
        iid = str(instance_id or "main")
        tid = str(task["id"])
        now = _now_iso()
        cfg_json = json.dumps(task.get("config") or {}, ensure_ascii=False)
        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT created_at FROM tasks WHERE instance_id = ? AND id = ?",
                (iid, tid),
            ).fetchone()
            created_at = str(existing["created_at"]) if existing else str(task.get("created_at") or now)
            conn.execute(
                """
                INSERT INTO tasks (
                    id, instance_id, name, action, command,
                    pre_command, pre_command_delay_seconds, post_command,
                    schedule_type, cron_expression, interval_minutes,
                    enabled, config_json, last_run, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(instance_id, id) DO UPDATE SET
                    name = excluded.name,
                    action = excluded.action,
                    command = excluded.command,
                    pre_command = excluded.pre_command,
                    pre_command_delay_seconds = excluded.pre_command_delay_seconds,
                    post_command = excluded.post_command,
                    schedule_type = excluded.schedule_type,
                    cron_expression = excluded.cron_expression,
                    interval_minutes = excluded.interval_minutes,
                    enabled = excluded.enabled,
                    config_json = excluded.config_json,
                    last_run = excluded.last_run,
                    updated_at = excluded.updated_at
                """,
                (
                    tid,
                    iid,
                    str(task.get("name") or tid),
                    str(task.get("action") or "command"),
                    str(task.get("command") or ""),
                    str(task.get("pre_command") or ""),
                    int(task.get("pre_command_delay_seconds") or 0),
                    str(task.get("post_command") or ""),
                    str(task.get("schedule_type") or "interval"),
                    str(task.get("cron_expression") or ""),
                    int(task.get("interval_minutes") or 0),
                    1 if task.get("enabled", True) else 0,
                    cfg_json,
                    task.get("last_run"),
                    created_at,
                    now,
                ),
            )
        tasks = self.load_tasks(iid)
        return next((t for t in tasks if t["id"] == tid), {})

    def load_tasks(self, instance_id: str = "main") -> List[Dict[str, Any]]:
        with self._connection(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE instance_id = ? ORDER BY created_at ASC, id ASC",
                (str(instance_id or "main"),),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["enabled"] = bool(d.get("enabled", 1))
                try:
                    d["config"] = json.loads(d.get("config_json") or "{}")
                except Exception:
                    d["config"] = {}
                out.append(d)
            return out

    def replace_tasks(self, instance_id: str, tasks: List[Dict[str, Any]]) -> None:
        iid = str(instance_id or "main")
        now = _now_iso()
        with self._connection(write=True) as conn:
            conn.execute("DELETE FROM tasks WHERE instance_id = ?", (iid,))
            for task in tasks:
                tid = str(task["id"])
                conn.execute(
                    """
                    INSERT INTO tasks (
                        id, instance_id, name, action, command,
                        pre_command, pre_command_delay_seconds, post_command,
                        schedule_type, cron_expression, interval_minutes,
                        enabled, config_json, last_run, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tid,
                        iid,
                        str(task.get("name") or tid),
                        str(task.get("action") or "command"),
                        str(task.get("command") or ""),
                        str(task.get("pre_command") or ""),
                        int(task.get("pre_command_delay_seconds") or 0),
                        str(task.get("post_command") or ""),
                        str(task.get("schedule_type") or "interval"),
                        str(task.get("cron_expression") or ""),
                        int(task.get("interval_minutes") or 0),
                        1 if task.get("enabled", True) else 0,
                        json.dumps(task.get("config") or {}, ensure_ascii=False),
                        task.get("last_run"),
                        str(task.get("created_at") or now),
                        now,
                    ),
                )

    def delete_task(self, instance_id: str, task_id: str) -> bool:
        with self._connection(write=True) as conn:
            cur = conn.execute(
                "DELETE FROM tasks WHERE instance_id = ? AND id = ?",
                (str(instance_id or "main"), str(task_id)),
            )
            return int(cur.rowcount or 0) > 0

    # activity_logs
    def add_activity_log(
        self,
        entry: Dict[str, Any],
        instance_id: str = "main",
        max_entries: int = 1500,
    ) -> int:
        iid = str(instance_id or "main")
        now_ts = float(entry.get("created_at") or time.time())
        now_iso = str(entry.get("iso") or _now_iso())
        ts_str = str(entry.get("timestamp") or now_iso)
        with self._connection(write=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO activity_logs (
                    instance_id, timestamp, iso, created_at, category, action, message, user, level
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    iid,
                    ts_str,
                    now_iso,
                    now_ts,
                    str(entry.get("category") or "Sistema"),
                    str(entry.get("action") or ""),
                    str(entry.get("message") or ""),
                    str(entry.get("user") or "Sistema"),
                    str(entry.get("level") or "info"),
                ),
            )
            if max_entries > 0:
                conn.execute(
                    """
                    DELETE FROM activity_logs
                    WHERE instance_id = ?
                      AND id NOT IN (
                          SELECT id FROM activity_logs
                          WHERE instance_id = ?
                          ORDER BY created_at DESC, id DESC
                          LIMIT ?
                      )
                    """,
                    (iid, iid, int(max_entries)),
                )
            return int(cur.lastrowid or 0)

    def load_activity_logs(
        self,
        instance_id: str = "main",
        category: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        iid = str(instance_id or "main")
        with self._connection(write=False) as conn:
            if category:
                rows = conn.execute(
                    """
                    SELECT * FROM activity_logs
                    WHERE instance_id = ? AND LOWER(category) = LOWER(?)
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (iid, str(category), int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM activity_logs
                    WHERE instance_id = ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (iid, int(limit)),
                ).fetchall()
            return [dict(r) for r in rows]

    def clear_activity_logs(self, instance_id: Optional[str] = None) -> int:
        """Clears activity_logs for a given instance_id, or all rows if instance_id is None."""
        with self._connection(write=True) as conn:
            if instance_id is None:
                cur = conn.execute("DELETE FROM activity_logs")
            else:
                cur = conn.execute(
                    "DELETE FROM activity_logs WHERE instance_id = ?",
                    (str(instance_id),),
                )
            return int(cur.rowcount or 0)

    def prune_activity_logs(self, cutoff_timestamp: float, instance_id: Optional[str] = None) -> int:
        with self._connection(write=True) as conn:
            if instance_id is None:
                cur = conn.execute(
                    "DELETE FROM activity_logs WHERE created_at < ?",
                    (float(cutoff_timestamp),),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM activity_logs WHERE instance_id = ? AND created_at < ?",
                    (str(instance_id), float(cutoff_timestamp)),
                )
            return int(cur.rowcount or 0)

    # webhooks (URL encrypted at rest with enc1$)
    def save_webhook(self, instance_id: str, config: Dict[str, Any]) -> None:
        iid = str(instance_id or "main")
        raw_url = str(config.get("url") or config.get("discord_webhook_url") or "")
        url_enc = self.encrypt_value(raw_url) if raw_url else ""
        enabled = 1 if config.get("enabled", bool(raw_url)) else 0
        language = str(config.get("language") or "es")
        events_json = json.dumps(config.get("events") or {}, ensure_ascii=False)

        extra = {
            k: v
            for k, v in config.items()
            if k not in ("url", "discord_webhook_url", "enabled", "language", "events")
        }
        config_json = json.dumps(extra, ensure_ascii=False)
        now = _now_iso()

        with self._connection(write=True) as conn:
            conn.execute(
                """
                INSERT INTO webhooks (
                    instance_id, url_enc, enabled, language, events_json, config_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(instance_id) DO UPDATE SET
                    url_enc = excluded.url_enc,
                    enabled = excluded.enabled,
                    language = excluded.language,
                    events_json = excluded.events_json,
                    config_json = excluded.config_json,
                    updated_at = excluded.updated_at
                """,
                (iid, url_enc, enabled, language, events_json, config_json, now),
            )

    def get_webhook(self, instance_id: str = "main") -> Optional[Dict[str, Any]]:
        iid = str(instance_id or "main")
        with self._connection(write=False) as conn:
            row = conn.execute("SELECT * FROM webhooks WHERE instance_id = ?", (iid,)).fetchone()
            if not row:
                return None
            url = self.decrypt_value(str(row["url_enc"] or ""))
            try:
                events = json.loads(row["events_json"] or "{}")
            except Exception:
                events = {}
            try:
                extra = json.loads(row["config_json"] or "{}")
            except Exception:
                extra = {}
            result: Dict[str, Any] = dict(extra) if isinstance(extra, dict) else {}
            result.update(
                {
                    "instance_id": iid,
                    "url": url,
                    "enabled": bool(row["enabled"]),
                    "language": str(row["language"] or "es"),
                    "events": events,
                    "updated_at": str(row["updated_at"]),
                }
            )
            return result

    def delete_webhook(self, instance_id: str) -> bool:
        with self._connection(write=True) as conn:
            cur = conn.execute("DELETE FROM webhooks WHERE instance_id = ?", (str(instance_id),))
            return int(cur.rowcount or 0) > 0

    # players
    def upsert_player(self, instance_id: str, steam_id: str, data: Dict[str, Any]) -> None:
        iid = str(instance_id or "main")
        sid = str(steam_id).strip()
        with self._connection(write=True) as conn:
            conn.execute(
                """
                INSERT INTO players (
                    instance_id, steam_id, name, tribe_name, first_seen, last_seen,
                    last_timestamp, playtime_seconds, data_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(instance_id, steam_id) DO UPDATE SET
                    name = excluded.name,
                    tribe_name = excluded.tribe_name,
                    first_seen = excluded.first_seen,
                    last_seen = excluded.last_seen,
                    last_timestamp = excluded.last_timestamp,
                    playtime_seconds = excluded.playtime_seconds,
                    data_json = excluded.data_json
                """,
                (
                    iid,
                    sid,
                    str(data.get("name") or ""),
                    str(data.get("tribe_name") or ""),
                    str(data.get("first_seen") or ""),
                    str(data.get("last_seen") or ""),
                    float(data.get("last_timestamp") or 0),
                    int(data.get("playtime_seconds") or 0),
                    json.dumps(data, ensure_ascii=False),
                ),
            )

    def load_players(self, instance_id: str = "main") -> Dict[str, Dict[str, Any]]:
        iid = str(instance_id or "main")
        with self._connection(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM players WHERE instance_id = ? ORDER BY last_timestamp DESC",
                (iid,),
            ).fetchall()
            out: Dict[str, Dict[str, Any]] = {}
            for r in rows:
                try:
                    parsed = json.loads(r["data_json"] or "{}")
                except Exception:
                    parsed = {}
                if not isinstance(parsed, dict):
                    parsed = {}
                parsed.setdefault("steam_id", str(r["steam_id"]))
                parsed.setdefault("name", str(r["name"]))
                parsed.setdefault("tribe_name", str(r["tribe_name"]))
                parsed.setdefault("first_seen", str(r["first_seen"]))
                parsed.setdefault("last_seen", str(r["last_seen"]))
                parsed.setdefault("last_timestamp", float(r["last_timestamp"]))
                parsed.setdefault("playtime_seconds", int(r["playtime_seconds"]))
                out[str(r["steam_id"])] = parsed
            return out

    def save_players(self, instance_id: str, player_map: Dict[str, Dict[str, Any]]) -> None:
        iid = str(instance_id or "main")
        with self._connection(write=True) as conn:
            conn.execute("DELETE FROM players WHERE instance_id = ?", (iid,))
            for sid, data in (player_map or {}).items():
                payload = data if isinstance(data, dict) else {}
                conn.execute(
                    """
                    INSERT INTO players (
                        instance_id, steam_id, name, tribe_name, first_seen, last_seen,
                        last_timestamp, playtime_seconds, data_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        iid,
                        str(sid),
                        str(payload.get("name") or ""),
                        str(payload.get("tribe_name") or ""),
                        str(payload.get("first_seen") or ""),
                        str(payload.get("last_seen") or ""),
                        float(payload.get("last_timestamp") or 0),
                        int(payload.get("playtime_seconds") or 0),
                        json.dumps(payload, ensure_ascii=False),
                    ),
                )

    def delete_player(self, instance_id: str, steam_id: str) -> bool:
        with self._connection(write=True) as conn:
            cur = conn.execute(
                "DELETE FROM players WHERE instance_id = ? AND steam_id = ?",
                (str(instance_id or "main"), str(steam_id)),
            )
            return int(cur.rowcount or 0) > 0

    # revoked_tokens
    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(str(token).encode("utf-8")).hexdigest()

    def add_revoked_token(self, token: str, expires_at: float) -> None:
        now = time.time()
        th = self._hash_token(token)
        with self._connection(write=True) as conn:
            conn.execute(
                """
                INSERT INTO revoked_tokens (token_hash, expires_at, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(token_hash) DO UPDATE SET expires_at = excluded.expires_at
                """,
                (th, float(expires_at), now),
            )

    def is_token_revoked(self, token: str) -> bool:
        now = time.time()
        th = self._hash_token(token)
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT 1 FROM revoked_tokens WHERE token_hash = ? AND expires_at > ?",
                (th, now),
            ).fetchone()
            return row is not None

    def load_revoked_tokens(self) -> Set[str]:
        now = time.time()
        with self._connection(write=False) as conn:
            rows = conn.execute(
                "SELECT token_hash FROM revoked_tokens WHERE expires_at > ?",
                (now,),
            ).fetchall()
            return {str(r["token_hash"]) for r in rows}

    def prune_revoked_tokens(self, max_rows: int = 10000) -> int:
        now = time.time()
        with self._connection(write=True) as conn:
            cur = conn.execute("DELETE FROM revoked_tokens WHERE expires_at <= ?", (now,))
            removed = int(cur.rowcount or 0)
            if max_rows > 0:
                cur2 = conn.execute(
                    """
                    DELETE FROM revoked_tokens
                    WHERE token_hash NOT IN (
                        SELECT token_hash FROM revoked_tokens
                        ORDER BY created_at DESC
                        LIMIT ?
                    )
                    """,
                    (int(max_rows),),
                )
                removed += int(cur2.rowcount or 0)
            return removed

    # instance_alerts
    def create_instance_alert(
        self,
        instance_id: str,
        alert_type: str,
        severity: str,
        title: str,
        message: str,
    ) -> int:
        iid = str(instance_id or "main")
        atype = str(alert_type or "info")
        sev = str(severity or "warning")
        now = _now_iso()
        with self._connection(write=True) as conn:
            existing = conn.execute(
                """
                SELECT id FROM instance_alerts
                WHERE instance_id = ? AND alert_type = ? AND dismissed = 0
                ORDER BY id DESC LIMIT 1
                """,
                (iid, atype),
            ).fetchone()
            if existing:
                alert_id = int(existing["id"])
                conn.execute(
                    "UPDATE instance_alerts SET severity = ?, title = ?, message = ?, created_at = ? WHERE id = ?",
                    (sev, str(title), str(message), now, alert_id),
                )
                return alert_id
            cur = conn.execute(
                """
                INSERT INTO instance_alerts (
                    instance_id, alert_type, severity, title, message, dismissed, created_at, dismissed_at
                ) VALUES (?, ?, ?, ?, ?, 0, ?, '')
                """,
                (iid, atype, sev, str(title), str(message), now),
            )
            return int(cur.lastrowid or 0)

    def list_active_instance_alerts(self, instance_id: str = "main") -> List[Dict[str, Any]]:
        with self._connection(write=False) as conn:
            rows = conn.execute(
                """
                SELECT * FROM instance_alerts
                WHERE instance_id = ? AND dismissed = 0
                ORDER BY id DESC
                """,
                (str(instance_id or "main"),),
            ).fetchall()
            return [dict(r) for r in rows]

    def dismiss_instance_alert(self, instance_id: str, alert_id: int) -> bool:
        with self._connection(write=True) as conn:
            cur = conn.execute(
                """
                UPDATE instance_alerts
                SET dismissed = 1, dismissed_at = ?
                WHERE id = ? AND instance_id = ? AND dismissed = 0
                """,
                (_now_iso(), int(alert_id), str(instance_id or "main")),
            )
            return int(cur.rowcount or 0) > 0

    # RBAC: roles, users, instance_members
    @staticmethod
    def _row_to_role(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["is_system"] = bool(d.get("is_system", 0))
        try:
            perms = json.loads(d.get("permissions_json") or "[]")
            d["permissions"] = perms if isinstance(perms, list) else []
        except Exception:
            d["permissions"] = []
        return d

    @staticmethod
    def _row_to_user(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["id"] = int(d["id"])
        d["is_owner"] = bool(d.get("is_owner", 0))
        d["is_active"] = bool(d.get("is_active", 1))
        d["token_version"] = int(d.get("token_version", 1))
        d["email"] = str(d.get("email") or "")
        d["contact"] = str(d.get("contact") or "")
        d["totp_enabled"] = bool(d.get("totp_enabled", 0))
        return d

    @staticmethod
    def _row_to_instance_member(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["user_id"] = int(d["user_id"])
        raw_override = d.get("permissions_override_json")
        if raw_override is None:
            d["permissions_override"] = None
        else:
            try:
                parsed = json.loads(raw_override)
                d["permissions_override"] = parsed if isinstance(parsed, list) else []
            except Exception:
                d["permissions_override"] = []
        return d

    def create_role(
        self,
        role_id: str,
        name: str,
        permissions: List[str],
        description: str = "",
        is_system: bool = False,
    ) -> Dict[str, Any]:
        rid = str(role_id).strip().lower()
        rname = str(name).strip()
        now = _now_iso()
        perms_json = json.dumps(list(permissions or []), ensure_ascii=False)
        with self._connection(write=True) as conn:
            conn.execute(
                """
                INSERT INTO roles (
                    id, name, description, permissions_json, is_system, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (rid, rname, str(description or ""), perms_json, 1 if is_system else 0, now, now),
            )
        return self.get_role(rid) or {}

    def upsert_role(
        self,
        role_id: str,
        name: str,
        permissions: List[str],
        description: str = "",
        is_system: bool = False,
    ) -> Dict[str, Any]:
        rid = str(role_id).strip().lower()
        rname = str(name).strip()
        now = _now_iso()
        perms_json = json.dumps(list(permissions or []), ensure_ascii=False)
        with self._connection(write=True) as conn:
            existing = conn.execute("SELECT created_at FROM roles WHERE id = ?", (rid,)).fetchone()
            created_at = str(existing["created_at"]) if existing else now
            conn.execute(
                """
                INSERT INTO roles (
                    id, name, description, permissions_json, is_system, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    description = excluded.description,
                    permissions_json = excluded.permissions_json,
                    is_system = excluded.is_system,
                    updated_at = excluded.updated_at
                """,
                (rid, rname, str(description or ""), perms_json, 1 if is_system else 0, created_at, now),
            )
        return self.get_role(rid) or {}

    def get_role(self, role_id: str) -> Optional[Dict[str, Any]]:
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM roles WHERE id = ?",
                (str(role_id).strip().lower(),),
            ).fetchone()
            return self._row_to_role(row) if row else None

    def get_role_by_name(self, name: str) -> Optional[Dict[str, Any]]:
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM roles WHERE LOWER(name) = LOWER(?)",
                (str(name).strip(),),
            ).fetchone()
            return self._row_to_role(row) if row else None

    def list_roles(self) -> List[Dict[str, Any]]:
        with self._connection(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM roles ORDER BY is_system DESC, created_at ASC, id ASC"
            ).fetchall()
            return [self._row_to_role(r) for r in rows]

    def update_role(
        self,
        role_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        permissions: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        rid = str(role_id).strip().lower()
        now = _now_iso()
        with self._connection(write=True) as conn:
            row = conn.execute("SELECT * FROM roles WHERE id = ?", (rid,)).fetchone()
            if not row:
                return None
            new_name = str(name).strip() if name is not None else str(row["name"])
            new_desc = str(description) if description is not None else str(row["description"])
            new_perms = (
                json.dumps(list(permissions), ensure_ascii=False)
                if permissions is not None
                else str(row["permissions_json"])
            )
            conn.execute(
                """
                UPDATE roles
                SET name = ?, description = ?, permissions_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_name, new_desc, new_perms, now, rid),
            )
        return self.get_role(rid)

    def count_role_references(self, role_id: str) -> int:
        rid = str(role_id).strip().lower()
        with self._connection(write=False) as conn:
            u_cnt = conn.execute(
                "SELECT COUNT(*) FROM users WHERE role_id = ?", (rid,)
            ).fetchone()[0]
            m_cnt = conn.execute(
                "SELECT COUNT(*) FROM instance_members WHERE role_id = ?", (rid,)
            ).fetchone()[0]
            return int(u_cnt or 0) + int(m_cnt or 0)

    def delete_role(self, role_id: str) -> bool:
        with self._connection(write=True) as conn:
            cur = conn.execute(
                "DELETE FROM roles WHERE id = ?",
                (str(role_id).strip().lower(),),
            )
            return int(cur.rowcount or 0) > 0

    def create_user(
        self,
        username: str,
        password_hash: str,
        role_id: str,
        display_name: str = "",
        is_owner: bool = False,
        is_active: bool = True,
    ) -> Dict[str, Any]:
        uname = str(username).strip().lower()
        rid = str(role_id).strip().lower()
        now = _now_iso()
        with self._connection(write=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO users (
                    username, display_name, password_hash, role_id,
                    is_owner, is_active, token_version, created_at, updated_at, last_login_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, '')
                """,
                (
                    uname,
                    str(display_name or uname),
                    str(password_hash),
                    rid,
                    1 if is_owner else 0,
                    1 if is_active else 0,
                    now,
                    now,
                ),
            )
            uid = int(cur.lastrowid or 0)
        return self.get_user(uid) or {}

    def get_user(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE id = ?",
                (int(user_id),),
            ).fetchone()
            return self._row_to_user(row) if row else None

    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE LOWER(username) = LOWER(?)",
                (str(username).strip(),),
            ).fetchone()
            return self._row_to_user(row) if row else None

    def list_users(self) -> List[Dict[str, Any]]:
        with self._connection(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM users ORDER BY is_owner DESC, id ASC"
            ).fetchall()
            return [self._row_to_user(r) for r in rows]

    def count_users(self) -> int:
        with self._connection(write=False) as conn:
            row = conn.execute("SELECT COUNT(*) FROM users").fetchone()
            return int(row[0] or 0) if row else 0

    def count_active_owners(self) -> int:
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM users WHERE is_owner = 1 AND is_active = 1"
            ).fetchone()
            return int(row[0] or 0) if row else 0

    def update_user(
        self,
        user_id: int,
        display_name: Optional[str] = None,
        role_id: Optional[str] = None,
        is_owner: Optional[bool] = None,
        is_active: Optional[bool] = None,
        password_hash: Optional[str] = None,
        increment_token_version: bool = False,
        last_login_at: Optional[str] = None,
        username: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        uid = int(user_id)
        now = _now_iso()
        with self._connection(write=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            if not row:
                return None
            new_username = str(username).strip().lower() if username is not None else str(row["username"])
            new_display = str(display_name) if display_name is not None else str(row["display_name"])
            new_role = str(role_id).strip().lower() if role_id is not None else str(row["role_id"])
            new_owner = (1 if is_owner else 0) if is_owner is not None else int(row["is_owner"])
            new_active = (1 if is_active else 0) if is_active is not None else int(row["is_active"])
            new_pw = str(password_hash) if password_hash is not None else str(row["password_hash"])
            new_tv = int(row["token_version"]) + (1 if increment_token_version else 0)
            new_last_login = str(last_login_at) if last_login_at is not None else str(row["last_login_at"])
            conn.execute(
                """
                UPDATE users
                SET username = ?, display_name = ?, role_id = ?, is_owner = ?, is_active = ?,
                    password_hash = ?, token_version = ?, updated_at = ?, last_login_at = ?
                WHERE id = ?
                """,
                (
                    new_username,
                    new_display,
                    new_role,
                    new_owner,
                    new_active,
                    new_pw,
                    new_tv,
                    now,
                    new_last_login,
                    uid,
                ),
            )
        return self.get_user(uid)

    def increment_user_token_version(self, user_id: int) -> Optional[int]:
        uid = int(user_id)
        now = _now_iso()
        with self._connection(write=True) as conn:
            cur = conn.execute(
                "UPDATE users SET token_version = token_version + 1, updated_at = ? WHERE id = ?",
                (now, uid),
            )
            if int(cur.rowcount or 0) == 0:
                return None
            row = conn.execute("SELECT token_version FROM users WHERE id = ?", (uid,)).fetchone()
            return int(row["token_version"]) if row else None

    def delete_user(self, user_id: int) -> bool:
        with self._connection(write=True) as conn:
            cur = conn.execute("DELETE FROM users WHERE id = ?", (int(user_id),))
            return int(cur.rowcount or 0) > 0

    def upsert_instance_member(
        self,
        user_id: int,
        instance_id: str,
        role_id: Optional[str] = None,
        permissions_override: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        uid = int(user_id)
        iid = str(instance_id).strip()
        rid = str(role_id).strip().lower() if role_id is not None else None
        override_json = (
            json.dumps(list(permissions_override), ensure_ascii=False)
            if permissions_override is not None
            else None
        )
        now = _now_iso()
        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT created_at FROM instance_members WHERE user_id = ? AND instance_id = ?",
                (uid, iid),
            ).fetchone()
            created_at = str(existing["created_at"]) if existing else now
            conn.execute(
                """
                INSERT INTO instance_members (
                    user_id, instance_id, role_id, permissions_override_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, instance_id) DO UPDATE SET
                    role_id = excluded.role_id,
                    permissions_override_json = excluded.permissions_override_json,
                    updated_at = excluded.updated_at
                """,
                (uid, iid, rid, override_json, created_at, now),
            )
        return self.get_instance_member(uid, iid) or {}

    def get_instance_member(self, user_id: int, instance_id: str) -> Optional[Dict[str, Any]]:
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM instance_members WHERE user_id = ? AND instance_id = ?",
                (int(user_id), str(instance_id).strip()),
            ).fetchone()
            return self._row_to_instance_member(row) if row else None

    def list_instance_members(
        self,
        user_id: Optional[int] = None,
        instance_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        with self._connection(write=False) as conn:
            if user_id is not None and instance_id is not None:
                rows = conn.execute(
                    "SELECT * FROM instance_members WHERE user_id = ? AND instance_id = ? ORDER BY instance_id ASC",
                    (int(user_id), str(instance_id).strip()),
                ).fetchall()
            elif user_id is not None:
                rows = conn.execute(
                    "SELECT * FROM instance_members WHERE user_id = ? ORDER BY (instance_id = '*') DESC, instance_id ASC",
                    (int(user_id),),
                ).fetchall()
            elif instance_id is not None:
                rows = conn.execute(
                    "SELECT * FROM instance_members WHERE instance_id = ? ORDER BY user_id ASC",
                    (str(instance_id).strip(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM instance_members ORDER BY user_id ASC, instance_id ASC"
                ).fetchall()
            return [self._row_to_instance_member(r) for r in rows]

    def replace_user_instance_members(
        self,
        user_id: int,
        members: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        uid = int(user_id)
        now = _now_iso()
        with self._connection(write=True) as conn:
            conn.execute("DELETE FROM instance_members WHERE user_id = ?", (uid,))
            for item in members:
                iid = str(item["instance_id"]).strip()
                rid_raw = item.get("role_id")
                rid = str(rid_raw).strip().lower() if rid_raw is not None else None
                override = item.get("permissions_override")
                override_json = (
                    json.dumps(list(override), ensure_ascii=False)
                    if override is not None
                    else None
                )
                conn.execute(
                    """
                    INSERT INTO instance_members (
                        user_id, instance_id, role_id, permissions_override_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (uid, iid, rid, override_json, now, now),
                )
        return self.list_instance_members(user_id=uid)

    def delete_instance_member(self, user_id: int, instance_id: str) -> bool:
        with self._connection(write=True) as conn:
            cur = conn.execute(
                "DELETE FROM instance_members WHERE user_id = ? AND instance_id = ?",
                (int(user_id), str(instance_id).strip()),
            )
            return int(cur.rowcount or 0) > 0

    def delete_user_instance_members(self, user_id: int) -> int:
        with self._connection(write=True) as conn:
            cur = conn.execute(
                "DELETE FROM instance_members WHERE user_id = ?",
                (int(user_id),),
            )
            return int(cur.rowcount or 0)

    # Bootstrap e importación idempotente JSON -> SQLite
    @staticmethod
    def _read_json_file(
        path: Path, expected_type: type
    ) -> Tuple[str, Any, Optional[str]]:
        """
        Reads and validates a legacy JSON file without modifying it.
        Returns (status, parsed_data, error_message) where status is one of:
          'missing', 'empty', 'ok', 'error'
        """
        if not path.exists() or not path.is_file():
            return "missing", None, None
        try:
            raw = path.read_text(encoding="utf-8")
        except Exception as exc:
            return "error", None, f"Error leyendo {path.name}: {exc}"
        if not raw.strip():
            return "empty", None, None
        try:
            parsed = json.loads(raw)
        except Exception as exc:
            return "error", None, f"Error parseando JSON {path.name}: {exc}"
        if not isinstance(parsed, expected_type):
            return (
                "error",
                None,
                f"Estructura inesperada en {path.name}: se esperaba {expected_type.__name__}, recibido {type(parsed).__name__}",
            )
        return "ok", parsed, None

    @staticmethod
    def _backup_legacy_json_files(
        state_dir: Path, source_files: List[Path]
    ) -> Optional[Path]:
        """
        Copies existing legacy JSON files into
        <state_dir>/json_migration_backup_<YYYYMMDD_HHMMSS>/ without modifying originals.
        Returns the backup directory path, or None if no source JSON files exist.
        """
        existing = [p for p in source_files if p.exists() and p.is_file()]
        if not existing:
            return None

        state_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        backup_dir = state_dir / f"json_migration_backup_{ts}"
        suffix = 1
        while backup_dir.exists():
            backup_dir = state_dir / f"json_migration_backup_{ts}_{suffix}"
            suffix += 1
        backup_dir.mkdir(parents=True, exist_ok=True)

        for src in existing:
            shutil.copy2(src, backup_dir / src.name)
        return backup_dir

    def _encrypt_mapping_secrets(
        self, data: Dict[str, Any], secret_keys: Tuple[str, ...]
    ) -> Dict[str, Any]:
        """Returns a shallow copy of data with specified non-empty string keys encrypted via enc1$."""
        out = dict(data)
        for key in secret_keys:
            val = out.get(key)
            if isinstance(val, str) and val.strip():
                out[key] = self.encrypt_value(val)
        return out

    def bootstrap_and_migrate(self, settings_obj: Any = None) -> Dict[str, Any]:
        """
        Initializes the SQLite WAL schema and performs an atomic, idempotent
        one-time migration from the 4 legacy JSON files:
          - ark_panel_config.json
          - ark_cluster_instances.json
          - ark_players.json
          - activity_logs.json

        Original JSON files are never modified or deleted. Existing JSON files
        are backed up into <settings.state_dir>/json_migration_backup_<YYYYMMDD_HHMMSS>/
        before any migration writes occur.
        """
        if settings_obj is None:
            from app.config import settings as settings_obj

        target_db_raw = getattr(settings_obj, "db_path", None)
        target_db_path = Path(target_db_raw).resolve() if target_db_raw else self.db_path
        settings_secret = str(getattr(settings_obj, "secret_key", "") or "")

        with self._lock:
            if target_db_path != self.db_path:
                secret_to_use = (
                    self._secret_key_override
                    if self._secret_key_override is not None
                    else (settings_secret or None)
                )
                self.rebind(target_db_path, secret_key=secret_to_use)
            else:
                if self._secret_key_override is None and settings_secret:
                    self._secret_key_override = settings_secret
                if not self._initialized:
                    self.init_schema()

            existing_done = self.get_meta_json(MIGRATION_FLAG_KEY)
            if isinstance(existing_done, dict) and existing_done.get("done") is True:
                return {
                    "skipped": True,
                    "already_migrated": True,
                    "backup_dir": None,
                    "flag": existing_done,
                }

            progress = self.get_meta_json(MIGRATION_PROGRESS_KEY)
            if not isinstance(progress, dict):
                progress = {}
            completed_steps: Dict[str, bool] = (
                dict(progress.get("completed_steps") or {})
                if isinstance(progress.get("completed_steps"), dict)
                else {}
            )

            ark_data_dir = Path(getattr(settings_obj, "ark_data_dir", self.db_path.parent.parent)).resolve()
            state_dir_raw = getattr(settings_obj, "state_dir", None)
            state_dir = Path(state_dir_raw).resolve() if state_dir_raw else self.db_path.parent

            panel_cfg_path = ark_data_dir / "ark_panel_config.json"
            cluster_path = ark_data_dir / "ark_cluster_instances.json"
            players_path = ark_data_dir / "ark_players.json"
            activity_path = ark_data_dir / "activity_logs.json"

            # Fallback for activity_logs.json matching ActivityManager.__init__
            if not activity_path.exists():
                base_dir_raw = getattr(settings_obj, "base_dir", None)
                if base_dir_raw:
                    alt_activity = Path(base_dir_raw).resolve() / "data" / "activity_logs.json"
                    if alt_activity.exists() and alt_activity != activity_path:
                        activity_path = alt_activity

            source_files = [panel_cfg_path, cluster_path, players_path, activity_path]

            # 1. Back up existing JSON files before any migration write (only once)
            backup_dir_str: Optional[str] = progress.get("backup_dir")
            if not backup_dir_str:
                try:
                    backup_path = self._backup_legacy_json_files(state_dir, source_files)
                    backup_dir_str = str(backup_path) if backup_path else None
                except Exception as exc:
                    logger.error("[Database] Error creando respaldo previo de JSON: %s", exc)
                    return {
                        "skipped": False,
                        "already_migrated": False,
                        "backup_dir": None,
                        "errors": {"backup": str(exc)},
                    }

            # 2. Parse each pending JSON file safely (errors do not crash startup)
            errors: Dict[str, str] = {}
            sources_status: Dict[str, str] = dict(progress.get("sources") or {})

            panel_status, panel_data, panel_err = (
                ("already_done", None, None)
                if completed_steps.get("panel_config")
                else self._read_json_file(panel_cfg_path, dict)
            )
            if panel_err:
                logger.error("[Database] %s", panel_err)
                errors["ark_panel_config.json"] = panel_err
                sources_status["ark_panel_config.json"] = "error"
            elif panel_status != "already_done":
                sources_status["ark_panel_config.json"] = panel_status

            cluster_status, cluster_data, cluster_err = (
                ("already_done", None, None)
                if completed_steps.get("cluster_instances")
                else self._read_json_file(cluster_path, dict)
            )
            if cluster_err:
                logger.error("[Database] %s", cluster_err)
                errors["ark_cluster_instances.json"] = cluster_err
                sources_status["ark_cluster_instances.json"] = "error"
            elif cluster_status != "already_done":
                sources_status["ark_cluster_instances.json"] = cluster_status

            players_status, players_data, players_err = (
                ("already_done", None, None)
                if completed_steps.get("players")
                else self._read_json_file(players_path, dict)
            )
            if players_err:
                logger.error("[Database] %s", players_err)
                errors["ark_players.json"] = players_err
                sources_status["ark_players.json"] = "error"
            elif players_status != "already_done":
                sources_status["ark_players.json"] = players_status

            activity_status, activity_data, activity_err = (
                ("already_done", None, None)
                if completed_steps.get("activity_logs")
                else self._read_json_file(activity_path, list)
            )
            if activity_err:
                logger.error("[Database] %s", activity_err)
                errors["activity_logs.json"] = activity_err
                sources_status["activity_logs.json"] = "error"
            elif activity_status != "already_done":
                sources_status["activity_logs.json"] = activity_status

            # Fallback secret key from panel_data if neither override nor settings provided one
            if not self._get_secret_key() and isinstance(panel_data, dict):
                cfg_secret = str(panel_data.get("secret_key") or "").strip()
                if cfg_secret:
                    self._secret_key_override = cfg_secret

            counts: Dict[str, int] = dict(
                progress.get("counts")
                or {
                    "instances": 0,
                    "runtime_config_keys": 0,
                    "webhooks": 0,
                    "tasks": 0,
                    "players": 0,
                    "activity_logs": 0,
                }
            )
            now_iso = _now_iso()

            default_world = str(
                (panel_data.get("world") if isinstance(panel_data, dict) else None)
                or getattr(settings_obj, "world", "TheIsland")
                or "TheIsland"
            )
            default_session = str(
                (panel_data.get("session_name") if isinstance(panel_data, dict) else None)
                or getattr(settings_obj, "session_name", "ARK Server")
                or "ARK Server"
            )
            try:
                default_max_players = int(
                    (panel_data.get("max_players") if isinstance(panel_data, dict) else None)
                    or getattr(settings_obj, "max_players", 20)
                    or 20
                )
            except Exception:
                default_max_players = 20
            default_server_port = int(getattr(settings_obj, "server_port", 7777) or 7777)
            default_query_port = int(getattr(settings_obj, "query_port", 27015) or 27015)
            default_rcon_port = int(getattr(settings_obj, "rcon_port", 27020) or 27020)

            # 3. Atomic SQLite transaction respecting PRAGMA foreign_keys=ON order
            try:
                with self._connection(write=True) as conn:
                    # 3a. Guarantee 'main' and all cluster instances exist FIRST
                    known_instances: Set[str] = {
                        str(r["id"])
                        for r in conn.execute("SELECT id FROM instances").fetchall()
                    }

                    def _upsert_inst_tx(iid: str, raw_inst: Dict[str, Any]) -> None:
                        map_val = str(
                            raw_inst.get("map")
                            or raw_inst.get("map_name")
                            or default_world
                        )
                        map_title = "The Island" if map_val.lower() == "theisland" else map_val
                        inst_name = str(raw_inst.get("name") or map_title)
                        alt_save = str(raw_inst.get("alt_save_dir") or map_val)
                        s_port = int(raw_inst.get("server_port") or default_server_port)
                        q_port = int(raw_inst.get("query_port") or default_query_port)
                        r_port = int(raw_inst.get("rcon_port") or default_rcon_port)
                        m_players = int(raw_inst.get("max_players") or default_max_players)
                        enabled_int = 1 if raw_inst.get("enabled", True) else 0
                        created = str(raw_inst.get("created_at") or now_iso)

                        extra_cfg = {
                            k: v
                            for k, v in raw_inst.items()
                            if k
                            not in (
                                "id",
                                "name",
                                "map",
                                "map_name",
                                "alt_save_dir",
                                "server_port",
                                "query_port",
                                "rcon_port",
                                "max_players",
                                "enabled",
                                "created_at",
                            )
                        }
                        extra_cfg = self._encrypt_mapping_secrets(
                            extra_cfg, _INSTANCE_SECRET_KEYS
                        )
                        cfg_json = json.dumps(extra_cfg, ensure_ascii=False)

                        existing_row = conn.execute(
                            "SELECT created_at FROM instances WHERE id = ?", (iid,)
                        ).fetchone()
                        final_created = str(existing_row["created_at"]) if existing_row else created

                        conn.execute(
                            """
                            INSERT INTO instances (
                                id, name, map_name, alt_save_dir, server_port, query_port,
                                rcon_port, max_players, enabled, config_json, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(id) DO UPDATE SET
                                name = excluded.name,
                                map_name = excluded.map_name,
                                alt_save_dir = excluded.alt_save_dir,
                                server_port = excluded.server_port,
                                query_port = excluded.query_port,
                                rcon_port = excluded.rcon_port,
                                max_players = excluded.max_players,
                                enabled = excluded.enabled,
                                config_json = excluded.config_json,
                                updated_at = excluded.updated_at
                            """,
                            (
                                iid,
                                inst_name,
                                map_val,
                                alt_save,
                                s_port,
                                q_port,
                                r_port,
                                m_players,
                                enabled_int,
                                cfg_json,
                                final_created,
                                now_iso,
                            ),
                        )
                        known_instances.add(iid)

                    if cluster_status == "ok" and isinstance(cluster_data, dict):
                        inst_migrated = 0
                        # Insert 'main' first if present, else synthesize default 'main'
                        main_raw = cluster_data.get("main")
                        if isinstance(main_raw, dict):
                            _upsert_inst_tx("main", main_raw)
                            inst_migrated += 1
                        elif "main" not in known_instances:
                            _upsert_inst_tx(
                                "main",
                                {
                                    "id": "main",
                                    "map": default_world,
                                    "session_name": default_session,
                                    "server_port": default_server_port,
                                    "query_port": default_query_port,
                                    "rcon_port": default_rcon_port,
                                    "max_players": default_max_players,
                                    "alt_save_dir": default_world,
                                    "is_primary": True,
                                    "enabled": True,
                                },
                            )
                            inst_migrated += 1

                        for raw_key, raw_val in cluster_data.items():
                            if raw_key == "main" or not isinstance(raw_val, dict):
                                continue
                            iid = str(raw_val.get("id") or raw_key).strip()
                            if not iid:
                                continue
                            _upsert_inst_tx(iid, raw_val)
                            inst_migrated += 1

                        counts["instances"] = inst_migrated
                        completed_steps["cluster_instances"] = True
                        sources_status["ark_cluster_instances.json"] = "migrated"
                    elif cluster_status in ("missing", "empty"):
                        # Keep cluster empty on fresh installs (only create 'main' if legacy data below needs the FK)
                        completed_steps["cluster_instances"] = True
                    elif "main" not in known_instances:
                        # Ensure 'main' exists even if cluster JSON failed to parse
                        _upsert_inst_tx(
                            "main",
                            {
                                "id": "main",
                                "map": default_world,
                                "session_name": default_session,
                                "server_port": default_server_port,
                                "query_port": default_query_port,
                                "rcon_port": default_rcon_port,
                                "max_players": default_max_players,
                                "alt_save_dir": default_world,
                                "is_primary": True,
                                "enabled": True,
                            },
                        )

                    # 3b. Migrate ark_panel_config.json -> kv_meta, webhooks, optional tasks
                    if panel_status == "ok" and isinstance(panel_data, dict):
                        safe_cfg = self._encrypt_mapping_secrets(
                            panel_data, _PANEL_SECRET_KEYS
                        )
                        conn.execute(
                            "INSERT INTO kv_meta(key, value, updated_at) VALUES(?, ?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                            (
                                "runtime_config",
                                json.dumps(safe_cfg, ensure_ascii=False),
                                now_iso,
                            ),
                        )
                        counts["runtime_config_keys"] = len(safe_cfg)

                        # Migrate Discord webhook configuration if present
                        has_webhook_cfg = any(
                            k in panel_data
                            for k in (
                                "discord_webhook_url",
                                "discord_events",
                                "discord_language",
                            )
                        )
                        if has_webhook_cfg:
                            raw_url = str(panel_data.get("discord_webhook_url") or "").strip()
                            url_enc = self.encrypt_value(raw_url) if raw_url else ""
                            lang = str(panel_data.get("discord_language") or "es").strip().lower()
                            events = panel_data.get("discord_events")
                            if not isinstance(events, dict):
                                events = {}
                            enabled_wh = 1 if bool(raw_url) else 0
                            conn.execute(
                                """
                                INSERT INTO webhooks (
                                    instance_id, url_enc, enabled, language, events_json, config_json, updated_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                                ON CONFLICT(instance_id) DO UPDATE SET
                                    url_enc = excluded.url_enc,
                                    enabled = excluded.enabled,
                                    language = excluded.language,
                                    events_json = excluded.events_json,
                                    config_json = excluded.config_json,
                                    updated_at = excluded.updated_at
                                """,
                                (
                                    "main",
                                    url_enc,
                                    enabled_wh,
                                    lang,
                                    json.dumps(events, ensure_ascii=False),
                                    "{}",
                                    now_iso,
                                ),
                            )
                            counts["webhooks"] = 1

                        # Migrate any optional task list embedded in ark_panel_config.json
                        raw_tasks = panel_data.get("tasks") or panel_data.get("scheduled_tasks")
                        if isinstance(raw_tasks, list):
                            tasks_migrated = 0
                            for idx, task_item in enumerate(raw_tasks):
                                if not isinstance(task_item, dict):
                                    continue
                                tid = str(task_item.get("id") or f"migrated_task_{idx + 1}").strip()
                                tiid = str(task_item.get("instance_id") or "main").strip()
                                if tiid not in known_instances:
                                    tiid = "main"
                                conn.execute(
                                    """
                                    INSERT INTO tasks (
                                        id, instance_id, name, action, command,
                                        pre_command, pre_command_delay_seconds, post_command,
                                        schedule_type, cron_expression, interval_minutes,
                                        enabled, config_json, last_run, created_at, updated_at
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    ON CONFLICT(instance_id, id) DO UPDATE SET
                                        name = excluded.name,
                                        action = excluded.action,
                                        command = excluded.command,
                                        pre_command = excluded.pre_command,
                                        pre_command_delay_seconds = excluded.pre_command_delay_seconds,
                                        post_command = excluded.post_command,
                                        schedule_type = excluded.schedule_type,
                                        cron_expression = excluded.cron_expression,
                                        interval_minutes = excluded.interval_minutes,
                                        enabled = excluded.enabled,
                                        config_json = excluded.config_json,
                                        last_run = excluded.last_run,
                                        updated_at = excluded.updated_at
                                    """,
                                    (
                                        tid,
                                        tiid,
                                        str(task_item.get("name") or tid),
                                        str(task_item.get("action") or "command"),
                                        str(task_item.get("command") or ""),
                                        str(task_item.get("pre_command") or ""),
                                        int(task_item.get("pre_command_delay_seconds") or 0),
                                        str(task_item.get("post_command") or ""),
                                        str(task_item.get("schedule_type") or "interval"),
                                        str(task_item.get("cron_expression") or ""),
                                        int(task_item.get("interval_minutes") or 0),
                                        1 if task_item.get("enabled", True) else 0,
                                        json.dumps(task_item.get("config") or {}, ensure_ascii=False),
                                        task_item.get("last_run"),
                                        str(task_item.get("created_at") or now_iso),
                                        now_iso,
                                    ),
                                )
                                tasks_migrated += 1
                            counts["tasks"] = tasks_migrated

                        completed_steps["panel_config"] = True
                        sources_status["ark_panel_config.json"] = "migrated"
                    elif panel_status in ("missing", "empty"):
                        completed_steps["panel_config"] = True

                    # 3c. Migrate ark_players.json -> players
                    if players_status == "ok" and isinstance(players_data, dict):
                        players_migrated = 0
                        for sid_key, pdata in players_data.items():
                            if not isinstance(pdata, dict):
                                continue
                            sid = str(pdata.get("steam_id") or sid_key).strip()
                            if not sid:
                                continue
                            piid = str(pdata.get("instance_id") or "main").strip()
                            if piid not in known_instances:
                                piid = "main"
                            raw_ts = (
                                pdata.get("last_timestamp")
                                if pdata.get("last_timestamp") is not None
                                else pdata.get("last_ts", 0)
                            )
                            try:
                                last_ts = float(raw_ts or 0)
                            except Exception:
                                last_ts = 0.0
                            try:
                                playtime_sec = int(pdata.get("playtime_seconds") or 0)
                            except Exception:
                                playtime_sec = 0

                            conn.execute(
                                """
                                INSERT INTO players (
                                    instance_id, steam_id, name, tribe_name, first_seen, last_seen,
                                    last_timestamp, playtime_seconds, data_json
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                ON CONFLICT(instance_id, steam_id) DO UPDATE SET
                                    name = excluded.name,
                                    tribe_name = excluded.tribe_name,
                                    first_seen = excluded.first_seen,
                                    last_seen = excluded.last_seen,
                                    last_timestamp = excluded.last_timestamp,
                                    playtime_seconds = excluded.playtime_seconds,
                                    data_json = excluded.data_json
                                """,
                                (
                                    piid,
                                    sid,
                                    str(pdata.get("name") or ""),
                                    str(pdata.get("tribe_name") or ""),
                                    str(pdata.get("first_seen") or ""),
                                    str(pdata.get("last_seen") or ""),
                                    last_ts,
                                    playtime_sec,
                                    json.dumps(pdata, ensure_ascii=False),
                                ),
                            )
                            players_migrated += 1
                        counts["players"] = players_migrated
                        completed_steps["players"] = True
                        sources_status["ark_players.json"] = "migrated"
                    elif players_status in ("missing", "empty"):
                        completed_steps["players"] = True

                    # 3d. Migrate activity_logs.json -> activity_logs (chronological order)
                    if activity_status == "ok" and isinstance(activity_data, list):
                        logs_migrated = 0
                        for entry in reversed(activity_data):
                            if not isinstance(entry, dict):
                                continue
                            aiid = str(entry.get("instance_id") or "main").strip() or "main"
                            raw_ts = (
                                entry.get("created_at")
                                if entry.get("created_at") is not None
                                else entry.get("unix_time")
                            )
                            try:
                                created_ts = float(raw_ts) if raw_ts is not None else time.time()
                            except Exception:
                                created_ts = time.time()
                            iso_str = str(
                                entry.get("iso")
                                or datetime.fromtimestamp(created_ts, timezone.utc).isoformat()
                            )
                            ts_str = str(entry.get("timestamp") or iso_str)
                            conn.execute(
                                """
                                INSERT INTO activity_logs (
                                    instance_id, timestamp, iso, created_at,
                                    category, action, message, user, level
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    aiid,
                                    ts_str,
                                    iso_str,
                                    created_ts,
                                    str(entry.get("category") or "Sistema"),
                                    str(entry.get("action") or ""),
                                    str(entry.get("message") or ""),
                                    str(entry.get("user") or "Sistema"),
                                    str(entry.get("level") or "info"),
                                ),
                            )
                            logs_migrated += 1
                        counts["activity_logs"] = logs_migrated
                        completed_steps["activity_logs"] = True
                        sources_status["activity_logs.json"] = "migrated"
                    elif activity_status in ("missing", "empty"):
                        completed_steps["activity_logs"] = True

                    # 3e. Save progress & completion flag inside the same transaction
                    progress_payload = {
                        "version": 1,
                        "updated_at": now_iso,
                        "backup_dir": backup_dir_str,
                        "completed_steps": completed_steps,
                        "counts": counts,
                        "sources": sources_status,
                        "errors": errors,
                    }
                    conn.execute(
                        "INSERT INTO kv_meta(key, value, updated_at) VALUES(?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                        (
                            MIGRATION_PROGRESS_KEY,
                            json.dumps(progress_payload, ensure_ascii=False),
                            now_iso,
                        ),
                    )

                    if not errors:
                        done_payload = {
                            "done": True,
                            "version": 1,
                            "migrated_at": now_iso,
                            "backup_dir": backup_dir_str,
                            "counts": counts,
                            "sources": sources_status,
                        }
                        conn.execute(
                            "INSERT INTO kv_meta(key, value, updated_at) VALUES(?, ?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                            (
                                MIGRATION_FLAG_KEY,
                                json.dumps(done_payload, ensure_ascii=False),
                                now_iso,
                            ),
                        )
            except Exception as exc:
                logger.error("[Database] Error transaccional durante migración JSON -> SQLite: %s", exc)
                errors["transaction"] = str(exc)

            return {
                "skipped": False,
                "already_migrated": False,
                "done": not errors,
                "backup_dir": backup_dir_str,
                "counts": counts,
                "sources": sources_status,
                "errors": errors,
            }


    # Notification Logs (SMTP / Telegram)
    def append_notification_log(
        self,
        channel: str,
        recipient: str = "",
        subject: str = "",
        message: str = "",
        status: str = "sent",
        error: str = "",
        max_rows: int = 500,
    ) -> int:
        self.init_schema()
        now = _now_iso()
        with self._connection(write=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO notification_logs (channel, recipient, subject, message, status, error, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(channel or "system")[:32],
                    str(recipient or "")[:255],
                    str(subject or "")[:255],
                    str(message or "")[:2000],
                    str(status or "sent")[:32],
                    str(error or "")[:1000],
                    now,
                ),
            )
            row_id = int(cur.lastrowid or 0)
            if max_rows > 0:
                conn.execute(
                    """
                    DELETE FROM notification_logs
                    WHERE id NOT IN (SELECT id FROM notification_logs ORDER BY id DESC LIMIT ?)
                    """,
                    (int(max_rows),),
                )
            conn.commit()
            return row_id

    def list_notification_logs(self, limit: int = 100) -> List[Dict[str, Any]]:
        self.init_schema()
        lim = max(1, min(int(limit or 100), 500))
        with self._connection(write=False) as conn:
            rows = conn.execute(
                """
                SELECT id, channel, recipient, subject, message, status, error, created_at
                FROM notification_logs
                ORDER BY id DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
        return [dict(r) for r in rows]

    def clear_notification_logs(self) -> int:
        self.init_schema()
        with self._connection(write=True) as conn:
            cur = conn.execute("DELETE FROM notification_logs")
            conn.commit()
            return int(cur.rowcount or 0)

    # Perfil, 2FA (TOTP), passkeys y sesiones activas
    @staticmethod
    def hash_session_token(token: str) -> str:
        return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()

    def update_user_profile(
        self,
        user_id: int,
        *,
        display_name: Optional[str] = None,
        email: Optional[str] = None,
        contact: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        uid = int(user_id)
        now = _now_iso()
        with self._connection(write=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            if not row:
                return None
            new_display = str(display_name).strip() if display_name is not None else str(row["display_name"] or "")
            new_email = str(email).strip() if email is not None else str(row["email"] or "")
            new_contact = str(contact).strip() if contact is not None else str(row["contact"] or "")
            conn.execute(
                """
                UPDATE users
                SET display_name = ?, email = ?, contact = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_display, new_email, new_contact, now, uid),
            )
        return self.get_user(uid)

    def get_user_mfa_state(self, user_id: int) -> Dict[str, Any]:
        uid = int(user_id)
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT totp_secret_enc, totp_enabled, totp_last_step, backup_codes_json FROM users WHERE id = ?",
                (uid,),
            ).fetchone()
            pk_cnt_row = conn.execute(
                "SELECT COUNT(*) FROM user_passkeys WHERE user_id = ?",
                (uid,),
            ).fetchone()
        pk_count = int(pk_cnt_row[0] or 0) if pk_cnt_row else 0
        if not row:
            return {
                "totp_enabled": False,
                "totp_secret": "",
                "totp_last_step": 0,
                "backup_code_hashes": [],
                "passkeys_count": pk_count,
            }
        secret_enc = str(row["totp_secret_enc"] or "")
        secret_plain = self.decrypt_value(secret_enc) if secret_enc else ""
        try:
            b_hashes = json.loads(str(row["backup_codes_json"] or "[]"))
            if not isinstance(b_hashes, list):
                b_hashes = []
        except Exception:
            b_hashes = []
        return {
            "totp_enabled": bool(row["totp_enabled"]),
            "totp_secret": secret_plain,
            "totp_last_step": int(row["totp_last_step"] or 0),
            "backup_code_hashes": [str(x) for x in b_hashes],
            "passkeys_count": pk_count,
        }

    def enable_user_totp(
        self,
        user_id: int,
        secret_plain: str,
        backup_code_hashes: List[str],
    ) -> bool:
        uid = int(user_id)
        now = _now_iso()
        enc = self.encrypt_value(str(secret_plain))
        codes_json = json.dumps([str(h) for h in backup_code_hashes], ensure_ascii=False)
        with self._connection(write=True) as conn:
            cur = conn.execute(
                """
                UPDATE users
                SET totp_secret_enc = ?, totp_enabled = 1, backup_codes_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (enc, codes_json, now, uid),
            )
            return int(cur.rowcount or 0) > 0

    def disable_user_totp(self, user_id: int) -> bool:
        uid = int(user_id)
        now = _now_iso()
        with self._connection(write=True) as conn:
            cur = conn.execute(
                """
                UPDATE users
                SET totp_secret_enc = '', totp_enabled = 0, totp_last_step = 0,
                    backup_codes_json = '[]', updated_at = ?
                WHERE id = ?
                """,
                (now, uid),
            )
            return int(cur.rowcount or 0) > 0

    def update_user_totp_last_step(self, user_id: int, step: int) -> None:
        uid = int(user_id)
        with self._connection(write=True) as conn:
            conn.execute(
                "UPDATE users SET totp_last_step = ? WHERE id = ?",
                (int(step), uid),
            )

    def replace_user_backup_codes(self, user_id: int, backup_code_hashes: List[str]) -> None:
        uid = int(user_id)
        now = _now_iso()
        codes_json = json.dumps([str(h) for h in backup_code_hashes], ensure_ascii=False)
        with self._connection(write=True) as conn:
            conn.execute(
                "UPDATE users SET backup_codes_json = ?, updated_at = ? WHERE id = ?",
                (codes_json, now, uid),
            )

    # --- Passkeys (WebAuthn) ---
    @staticmethod
    def _row_to_passkey(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["id"] = int(d["id"])
        d["user_id"] = int(d["user_id"])
        d["sign_count"] = int(d.get("sign_count", 0) or 0)
        try:
            transports = json.loads(str(d.get("transports_json") or "[]"))
            d["transports"] = transports if isinstance(transports, list) else []
        except Exception:
            d["transports"] = []
        return d

    def list_user_passkeys(self, user_id: int) -> List[Dict[str, Any]]:
        with self._connection(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM user_passkeys WHERE user_id = ? ORDER BY id DESC",
                (int(user_id),),
            ).fetchall()
            return [self._row_to_passkey(r) for r in rows]

    def add_user_passkey(
        self,
        user_id: int,
        credential_id: str,
        public_key_b64: str,
        sign_count: int = 0,
        name: str = "Passkey",
        transports: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        now = _now_iso()
        clean_name = str(name or "Passkey").strip()[:64] or "Passkey"
        transports_json = json.dumps(list(transports or []), ensure_ascii=False)
        with self._connection(write=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO user_passkeys (
                    user_id, credential_id, public_key_b64, sign_count, name,
                    transports_json, created_at, last_used_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, '')
                """,
                (
                    int(user_id),
                    str(credential_id).strip(),
                    str(public_key_b64).strip(),
                    int(sign_count or 0),
                    clean_name,
                    transports_json,
                    now,
                ),
            )
            pk_id = int(cur.lastrowid or 0)
            row = conn.execute("SELECT * FROM user_passkeys WHERE id = ?", (pk_id,)).fetchone()
            return self._row_to_passkey(row) if row else {}

    def get_passkey_by_credential_id(self, credential_id: str) -> Optional[Dict[str, Any]]:
        cid = str(credential_id or "").strip().rstrip("=")
        if not cid:
            return None
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM user_passkeys WHERE credential_id = ?",
                (cid,),
            ).fetchone()
            return self._row_to_passkey(row) if row else None

    def update_passkey_usage(self, credential_id: str, sign_count: int) -> None:
        now = _now_iso()
        with self._connection(write=True) as conn:
            conn.execute(
                "UPDATE user_passkeys SET sign_count = ?, last_used_at = ? WHERE credential_id = ?",
                (int(sign_count or 0), now, str(credential_id).strip()),
            )

    def delete_user_passkey(self, user_id: int, passkey_id: int) -> bool:
        with self._connection(write=True) as conn:
            cur = conn.execute(
                "DELETE FROM user_passkeys WHERE id = ? AND user_id = ?",
                (int(passkey_id), int(user_id)),
            )
            return int(cur.rowcount or 0) > 0

    # --- Active User Sessions ---
    @staticmethod
    def _row_to_user_session(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["id"] = int(d["id"])
        d["user_id"] = int(d["user_id"])
        d["revoked"] = bool(d.get("revoked", 0))
        return d

    def record_user_session(
        self,
        user_id: int,
        token: str,
        *,
        method: str = "password",
        ip_address: str = "",
        user_agent: str = "",
        max_rows_per_user: int = 40,
    ) -> int:
        if not token:
            return 0
        uid = int(user_id)
        tok_hash = self.hash_session_token(token)
        now = _now_iso()
        with self._connection(write=True) as conn:
            conn.execute(
                """
                INSERT INTO user_sessions (
                    user_id, token_hash, method, ip_address, user_agent,
                    created_at, last_seen_at, revoked, revoked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, '')
                ON CONFLICT(token_hash) DO UPDATE SET
                    last_seen_at = excluded.last_seen_at,
                    ip_address = excluded.ip_address
                """,
                (
                    uid,
                    tok_hash,
                    str(method or "password")[:24],
                    str(ip_address or "")[:128],
                    str(user_agent or "")[:300],
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT id FROM user_sessions WHERE token_hash = ?",
                (tok_hash,),
            ).fetchone()
            sid = int(row["id"]) if row else 0
            if max_rows_per_user > 0:
                conn.execute(
                    """
                    DELETE FROM user_sessions
                    WHERE user_id = ?
                      AND id NOT IN (
                        SELECT id FROM user_sessions WHERE user_id = ? ORDER BY id DESC LIMIT ?
                      )
                    """,
                    (uid, uid, int(max_rows_per_user)),
                )
            return sid

    def list_user_sessions(self, user_id: int, limit: int = 20) -> List[Dict[str, Any]]:
        lim = max(1, min(int(limit or 20), 100))
        with self._connection(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM user_sessions WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (int(user_id), lim),
            ).fetchall()
            return [self._row_to_user_session(r) for r in rows]

    def is_session_revoked_by_token(self, token: str) -> bool:
        if not token:
            return False
        tok_hash = self.hash_session_token(token)
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT revoked FROM user_sessions WHERE token_hash = ?",
                (tok_hash,),
            ).fetchone()
            return bool(row and int(row["revoked"]) == 1)

    def revoke_session_by_token(self, token: str) -> bool:
        if not token:
            return False
        tok_hash = self.hash_session_token(token)
        now = _now_iso()
        with self._connection(write=True) as conn:
            cur = conn.execute(
                "UPDATE user_sessions SET revoked = 1, revoked_at = ? WHERE token_hash = ? AND revoked = 0",
                (now, tok_hash),
            )
            return int(cur.rowcount or 0) > 0

    def revoke_user_session(self, user_id: int, session_id: int) -> Optional[str]:
        uid = int(user_id)
        sid = int(session_id)
        now = _now_iso()
        with self._connection(write=True) as conn:
            row = conn.execute(
                "SELECT token_hash FROM user_sessions WHERE id = ? AND user_id = ?",
                (sid, uid),
            ).fetchone()
            if not row:
                return None
            tok_hash = str(row["token_hash"])
            conn.execute(
                "UPDATE user_sessions SET revoked = 1, revoked_at = ? WHERE id = ? AND user_id = ?",
                (now, sid, uid),
            )
            return tok_hash

    def revoke_other_user_sessions(self, user_id: int, current_token: str) -> int:
        uid = int(user_id)
        cur_hash = self.hash_session_token(current_token) if current_token else ""
        now = _now_iso()
        with self._connection(write=True) as conn:
            if cur_hash:
                cur = conn.execute(
                    """
                    UPDATE user_sessions
                    SET revoked = 1, revoked_at = ?
                    WHERE user_id = ? AND revoked = 0 AND token_hash != ?
                    """,
                    (now, uid, cur_hash),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE user_sessions
                    SET revoked = 1, revoked_at = ?
                    WHERE user_id = ? AND revoked = 0
                    """,
                    (now, uid),
                )
            return int(cur.rowcount or 0)

    def clear_revoked_user_sessions(self, user_id: int) -> int:
        """Elimina físicamente las sesiones ya revocadas de un usuario."""
        uid = int(user_id)
        with self._connection(write=True) as conn:
            cur = conn.execute(
                "DELETE FROM user_sessions WHERE user_id = ? AND revoked = 1",
                (uid,),
            )
            return int(cur.rowcount or 0)


# Lazy default instance (does not touch disk until first operation)
db = ArkDatabase(auto_init=False, persistent_connections=True)
