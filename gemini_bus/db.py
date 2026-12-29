"""SQLite WAL task, dock session & workspace quarantine database for gemini-subagent-win."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext, suppress
import datetime as dt
import json
from pathlib import Path
import sqlite3
import stat
import threading

from .config import (
    CHANNEL_SUBDIR, _is_pid_alive_win32, _strip_extended_prefix,
    ensure_real_dir, is_name_surrogate_reparse, pin_dir_handles,
    utc_now, workspaces_conflict,
)

TERMINAL_STATUSES = frozenset({'completed', 'failed', 'timed_out', 'cancelled', 'interrupted', 'rejected'})
DOCK_STOP_STATUSES = ('cancelled', 'timed_out', 'failed', 'interrupted')
DOCK_TERMINAL_STATUSES = frozenset({
    'completed', 'failed', 'timed_out', 'cancelled', 'interrupted', 'needs_login', 'needs_approval',
})

_DOCK_SESSION_COLS = frozenset({
    'session_id',
    'conversation_id',
    'conversation_url',
    'title',
    'cwd',
    'model',
    'mode',
    'turns',
    'status',
    'created_at',
    'updated_at',
    'last_task_id',
})
_DOCK_TASK_COLS = frozenset({
    'task_id',
    'session_id',
    'status',
    'cwd',
    'model',
    'mode',
    'prompt_path',
    'result_path',
    'summary',
    'reply_text',
    'reply_source',
    'error_code',
    'error_message',
    'created_at',
    'finished_at',
    'owner_pid',
    'owner_token',
    'heartbeat_at',
    'request_id',
    'request_sha',
    'host_commands',
    'send_invoked_at',
    'ambiguous',
})


_TASK_UPDATE_COLS = frozenset({
    'payload_sha', 'channel_dir', 'status', 'kind', 'cwd', 'workspace_key', 'cmd', 'engine', 'script', 'shell',
    'env_json', 'timeout_seconds', 'created_at', 'started_at', 'updated_at', 'finished_at', 'exit_code',
    'elapsed_seconds', 'output_lines', 'readable_lines', 'log_bytes', 'log_capped', 'truncated', 'summary',
    'next_read_json', 'error_code', 'error_message', 'log_path',
})
_TASK_INSERT_COLS = _TASK_UPDATE_COLS | {'id'}


def _norm_path(raw: str) -> str:
    return _strip_extended_prefix(Path(_strip_extended_prefix(raw)).resolve(strict=False))


def _norm_optional_path(raw: object) -> str:
    text = str(raw or '').strip()
    return _norm_path(text) if text else ''


def _redact_env_json(raw: object) -> str | None:
    try:
        parsed = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else None
    except (TypeError, ValueError, RecursionError):
        parsed = None
    if isinstance(parsed, dict) and parsed:
        return json.dumps({k: '<redacted>' for k in sorted(parsed)}, ensure_ascii=False)
    return None


def _norm_workspace_key(raw: str) -> str:
    cleaned = raw.strip()
    return _norm_path(cleaned).casefold() if cleaned else ''



class BusDB:
    def __init__(self, path: Path, *, read_only: bool = False, defer_open: bool = False):
        self.path = Path(_strip_extended_prefix(path))
        self.lock = threading.RLock()
        self.read_only = bool(read_only)
        self._schema_ready = False
        self._conn: sqlite3.Connection | None = None
        if not defer_open:
            with self.lock:
                self._ensure_conn()

    def _connect(self) -> sqlite3.Connection:
        if not self.read_only:
            ensure_real_dir(self.path.parent)
        with ExitStack() as pins:
            if not pin_dir_handles((self.path.parent,), pins):
                raise ValueError(f'数据库目录或祖先不能是符号链接、联接点或非目录: {self.path.parent}')
            for suffix in ('', '-wal', '-shm', '-journal'):
                path = Path(f'{self.path}{suffix}')
                try:
                    st = path.lstat()
                except FileNotFoundError:
                    if self.read_only and not suffix:
                        raise
                    continue
                if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
                    raise ValueError(f'数据库必须为普通文件: {path}')
            source = self.path.absolute().as_uri() + '?mode=ro' if self.read_only else str(self.path)
            conn = sqlite3.connect(source, uri=self.read_only, timeout=5.0, isolation_level=None, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.create_function('PY_CASEFOLD', 1, lambda s: '' if s is None else str(s).casefold())
            conn.execute('PRAGMA query_only=ON' if self.read_only else 'PRAGMA synchronous=NORMAL')
            conn.execute('PRAGMA busy_timeout=5000')
            return conn
        except BaseException:
            conn.close()
            raise

    def _ensure_conn(self) -> sqlite3.Connection:
        # Caller holds self.lock. Checking the handle requires no SQL round trip.
        if self._conn is not None:
            try:
                _ = self._conn.in_transaction
            except sqlite3.Error:
                self.close()
        if self._conn is None:
            self._conn = self._connect()
            if not self.read_only and not self._schema_ready:
                try:
                    self._init_schema()
                except BaseException:
                    self.close()
                    raise
        return self._conn

    @contextmanager
    def _tx(self, conn: sqlite3.Connection):
        if self.read_only:
            raise sqlite3.OperationalError('attempt to write a readonly database')
        try:
            conn.execute('BEGIN IMMEDIATE')
            yield
            conn.execute('COMMIT')
        except BaseException:
            try:
                if conn.in_transaction:
                    conn.execute('ROLLBACK')
            except sqlite3.Error:
                self.close()
            raise

    def close(self) -> None:
        with self.lock:
            if self._conn is not None:
                with suppress(sqlite3.Error):
                    self._conn.close()
                self._conn = None
                self._schema_ready = False

    def __enter__(self) -> BusDB:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self):
        if getattr(self, '_conn', None) is not None:
            try:
                self.close()
            except Exception:
                pass

    @staticmethod
    def _is_schema_ready_locked(conn: sqlite3.Connection) -> bool:
        if conn.execute('PRAGMA journal_mode').fetchone()[0].lower() != 'wal':
            return False
        objects = conn.execute("SELECT type, name FROM sqlite_master WHERE type IN ('table', 'index')").fetchall()
        tables = {name for kind, name in objects if kind == 'table'}
        indexes = {name for kind, name in objects if kind == 'index'}
        if not {'tasks', 'quarantined_workspaces', 'dock_sessions', 'dock_tasks'} <= tables:
            return False
        if not {
            'idx_tasks_status_created', 'idx_tasks_created', 'idx_dock_sessions_updated', 'idx_dock_sessions_conv',
            'idx_dock_tasks_session_created', 'idx_dock_tasks_created', 'idx_dock_tasks_request_id',
        } <= indexes:
            return False
        if 'idx_tasks_id_nocase' not in indexes and not conn.execute(
            'SELECT 1 FROM tasks GROUP BY LOWER(id) HAVING COUNT(*) > 1 LIMIT 1'
        ).fetchone():
            return False
        sessions = {r[1] for r in conn.execute('PRAGMA table_info(dock_sessions)')}
        tasks = {r[1] for r in conn.execute('PRAGMA table_info(dock_tasks)')}
        return (
            {'use_bus', 'model', 'mode'} <= sessions
            and {
                'model', 'mode', 'owner_pid', 'owner_token', 'heartbeat_at', 'reply_source',
                'request_id', 'request_sha', 'host_commands', 'send_invoked_at', 'ambiguous',
            } <= tasks
        )

    @staticmethod
    def _migrate_dock_session_columns(conn: sqlite3.Connection) -> None:
        cols = {r[1] for r in conn.execute('PRAGMA table_info(dock_sessions)')}
        if 'use_bus' not in cols:
            conn.execute('ALTER TABLE dock_sessions ADD COLUMN use_bus INTEGER NOT NULL DEFAULT 1')
        if 'model' not in cols:
            conn.execute("ALTER TABLE dock_sessions ADD COLUMN model TEXT NOT NULL DEFAULT 'neon'")
        if 'mode' not in cols:
            conn.execute("ALTER TABLE dock_sessions ADD COLUMN mode TEXT NOT NULL DEFAULT ''")

    @staticmethod
    def _migrate_dock_task_columns(conn: sqlite3.Connection) -> None:
        cols = {r[1] for r in conn.execute('PRAGMA table_info(dock_tasks)')}
        if 'model' not in cols:
            conn.execute("ALTER TABLE dock_tasks ADD COLUMN model TEXT NOT NULL DEFAULT ''")
        if 'mode' not in cols:
            conn.execute("ALTER TABLE dock_tasks ADD COLUMN mode TEXT NOT NULL DEFAULT ''")
        if 'owner_pid' not in cols:
            conn.execute('ALTER TABLE dock_tasks ADD COLUMN owner_pid INTEGER')
        if 'owner_token' not in cols:
            conn.execute("ALTER TABLE dock_tasks ADD COLUMN owner_token TEXT NOT NULL DEFAULT ''")
        if 'heartbeat_at' not in cols:
            conn.execute("ALTER TABLE dock_tasks ADD COLUMN heartbeat_at TEXT NOT NULL DEFAULT ''")
        if 'reply_source' not in cols:
            conn.execute("ALTER TABLE dock_tasks ADD COLUMN reply_source TEXT NOT NULL DEFAULT ''")
        if 'request_id' not in cols:
            conn.execute("ALTER TABLE dock_tasks ADD COLUMN request_id TEXT NOT NULL DEFAULT ''")
        if 'request_sha' not in cols:
            conn.execute("ALTER TABLE dock_tasks ADD COLUMN request_sha TEXT NOT NULL DEFAULT ''")
        if 'host_commands' not in cols:
            conn.execute('ALTER TABLE dock_tasks ADD COLUMN host_commands INTEGER NOT NULL DEFAULT 1')
        if 'send_invoked_at' not in cols:
            conn.execute("ALTER TABLE dock_tasks ADD COLUMN send_invoked_at TEXT NOT NULL DEFAULT ''")
        if 'ambiguous' not in cols:
            conn.execute('ALTER TABLE dock_tasks ADD COLUMN ambiguous INTEGER NOT NULL DEFAULT 0')

    @staticmethod
    def _create_dock_tables(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dock_sessions (
                session_id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL DEFAULT '',
                conversation_url TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                cwd TEXT NOT NULL DEFAULT '',
                use_bus INTEGER NOT NULL DEFAULT 1,
                model TEXT NOT NULL DEFAULT 'neon',
                mode TEXT NOT NULL DEFAULT '',
                turns INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_task_id TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dock_tasks (
                task_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                cwd TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                mode TEXT NOT NULL DEFAULT '',
                prompt_path TEXT NOT NULL DEFAULT '',
                result_path TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                reply_text TEXT NOT NULL DEFAULT '',
                reply_source TEXT NOT NULL DEFAULT '',
                error_code TEXT NOT NULL DEFAULT '',
                error_message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                finished_at TEXT NOT NULL DEFAULT '',
                owner_pid INTEGER,
                owner_token TEXT NOT NULL DEFAULT '',
                heartbeat_at TEXT NOT NULL DEFAULT '',
                request_id TEXT NOT NULL DEFAULT '',
                request_sha TEXT NOT NULL DEFAULT '',
                host_commands INTEGER NOT NULL DEFAULT 1,
                send_invoked_at TEXT NOT NULL DEFAULT '',
                ambiguous INTEGER NOT NULL DEFAULT 0
            )
            """
        )

    def _init_schema(self) -> None:
        if self.read_only:
            return
        with self.lock:
            conn = self._conn
            assert conn is not None
            if self._is_schema_ready_locked(conn):
                self._schema_ready = True
                return
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    payload_sha TEXT NOT NULL,
                    channel_dir TEXT NOT NULL,
                    status TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    workspace_key TEXT NOT NULL,
                    cmd TEXT NOT NULL DEFAULT '',
                    engine TEXT NOT NULL DEFAULT '',
                    script TEXT NOT NULL DEFAULT '',
                    shell TEXT NOT NULL DEFAULT 'pwsh',
                    env_json TEXT NOT NULL DEFAULT '{}',
                    timeout_seconds INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    started_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL DEFAULT '',
                    exit_code INTEGER,
                    elapsed_seconds REAL NOT NULL DEFAULT 0.0,
                    output_lines INTEGER NOT NULL DEFAULT 0,
                    readable_lines INTEGER NOT NULL DEFAULT 0,
                    log_bytes INTEGER NOT NULL DEFAULT 0,
                    log_capped INTEGER NOT NULL DEFAULT 0,
                    truncated INTEGER NOT NULL DEFAULT 0,
                    summary TEXT NOT NULL DEFAULT '',
                    next_read_json TEXT NOT NULL DEFAULT '',
                    error_code TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    log_path TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS quarantined_workspaces (
                    workspace_key TEXT PRIMARY KEY,
                    cwd TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute('CREATE INDEX IF NOT EXISTS idx_tasks_status_created ON tasks(status, created_at)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at DESC)')
            try:
                conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_id_nocase ON tasks(LOWER(id))')
            except sqlite3.IntegrityError:
                # Legacy databases can contain case collisions. insert() also checks under a write lock.
                if not conn.execute('SELECT 1 FROM tasks GROUP BY LOWER(id) HAVING COUNT(*) > 1 LIMIT 1').fetchone():
                    raise
            self._create_dock_tables(conn)
            # Concurrent CLI/MCP processes must not both attempt the same ALTER.
            with self._tx(conn):
                self._migrate_dock_session_columns(conn)
                self._migrate_dock_task_columns(conn)
            conn.execute('CREATE INDEX IF NOT EXISTS idx_dock_sessions_updated ON dock_sessions(updated_at DESC)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_dock_sessions_conv ON dock_sessions(conversation_id)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_dock_tasks_session_created ON dock_tasks(session_id, created_at DESC)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_dock_tasks_created ON dock_tasks(created_at DESC)')
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_dock_tasks_request_id "
                "ON dock_tasks(request_id) WHERE request_id != ''"
            )
            self._schema_ready = True

    def integrity_check(self) -> tuple[bool, str]:
        with self.lock:
            conn = self._ensure_conn()
            row = conn.execute('PRAGMA quick_check').fetchone()
            msg = str(row[0]) if row else 'unknown'
            return msg.lower() == 'ok', msg

    def get(self, task_id: str) -> dict | None:
        with self.lock:
            conn = self._ensure_conn()
            row = conn.execute('SELECT * FROM tasks WHERE id = ?', (task_id,)).fetchone()
            if row is None:
                row = conn.execute('SELECT * FROM tasks WHERE LOWER(id) = LOWER(?) LIMIT 1', (task_id,)).fetchone()
            return dict(row) if row is not None else None

    def insert(self, row: dict) -> None:
        cols = list(row.keys())
        invalid = set(cols) - _TASK_INSERT_COLS
        if invalid:
            raise ValueError(f'Unknown tasks columns: {sorted(invalid)}')
        marks = ','.join('?' for _ in cols)
        with self.lock:
            conn = self._ensure_conn()
            with self._tx(conn):
                if conn.execute('SELECT 1 FROM tasks WHERE LOWER(id) = LOWER(?)', (row['id'],)).fetchone():
                    raise sqlite3.IntegrityError('Task id already exists')
                conn.execute(f"INSERT INTO tasks ({','.join(cols)}) VALUES ({marks})", [row[c] for c in cols])

    def update(self, task_id: str, *, expected_status: str = '', **fields) -> bool:
        if not fields:
            return False
        fields['updated_at'] = utc_now()
        invalid = set(fields) - _TASK_UPDATE_COLS
        if invalid:
            raise ValueError(f'Unknown tasks columns: {sorted(invalid)}')
        where = 'id = ?'
        params = [task_id]
        if expected_status:
            where += ' AND status = ?'
            params.append(expected_status)
        with self.lock:
            conn = self._ensure_conn()
            with self._tx(conn):
                if not conn.execute('SELECT 1 FROM tasks WHERE id = ?', (task_id,)).fetchone():
                    match = conn.execute('SELECT id FROM tasks WHERE LOWER(id) = LOWER(?) LIMIT 1', (task_id,)).fetchone()
                    if not match:
                        return False
                    params[0] = match['id']
                if fields.get('status') in TERMINAL_STATUSES and 'env_json' not in fields:
                    row = conn.execute(f'SELECT env_json FROM tasks WHERE {where} LIMIT 1', params).fetchone()
                    if row:
                        redacted = _redact_env_json(row['env_json'])
                        if redacted is not None:
                            fields['env_json'] = redacted
                clause = ', '.join(f'{k} = ?' for k in fields)
                cur = conn.execute(f'UPDATE tasks SET {clause} WHERE {where}', [*fields.values(), *params])
            return cur.rowcount == 1

    def redact_task_env(self, task_id: str) -> bool:
        """Redact persisted env_json values once a task has started execution."""
        with self.lock:
            conn = self._ensure_conn()
            with self._tx(conn):
                row = conn.execute('SELECT id, env_json FROM tasks WHERE id = ?', (task_id,)).fetchone()
                if row is None:
                    row = conn.execute(
                        'SELECT id, env_json FROM tasks WHERE LOWER(id) = LOWER(?) LIMIT 1', (task_id,),
                    ).fetchone()
                if row is None:
                    return False
                redacted = _redact_env_json(row['env_json'])
                if redacted is None or redacted == row['env_json']:
                    return False
                cur = conn.execute(
                    'UPDATE tasks SET env_json = ?, updated_at = ? WHERE id = ?',
                    (redacted, utc_now(), row['id']),
                )
            return cur.rowcount == 1

    def by_status(self, status: str) -> list[dict]:
        with self.lock:
            conn = self._ensure_conn()
            rows = conn.execute('SELECT * FROM tasks WHERE status = ? ORDER BY created_at ASC', (status,)).fetchall()
            return [dict(r) for r in rows]

    def recent(self, limit: int = 20, status: str = '', cwd: str = '') -> list[dict]:
        clauses: list[str] = []
        params: list = []
        if status:
            clauses.append('status = ?')
            params.append(status)
        if cwd and cwd.strip():
            norm_cwd = _norm_path(cwd.strip())
            clauses.append('PY_CASEFOLD(cwd) = ?')
            params.append(norm_cwd.casefold())
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        params.append(max(1, min(int(limit), 200)))
        with self.lock:
            conn = self._ensure_conn()
            rows = conn.execute(f'SELECT * FROM tasks {where} ORDER BY created_at DESC LIMIT ?', params).fetchall()
            return [dict(r) for r in rows]

    def quarantine(self, workspace_key: str, cwd: str, task_id: str, reason: str) -> None:
        key = _norm_workspace_key(workspace_key)
        with self.lock:
            conn = self._ensure_conn()
            conn.execute(
                """
                INSERT INTO quarantined_workspaces (workspace_key, cwd, task_id, reason, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(workspace_key) DO UPDATE SET
                    cwd=excluded.cwd, task_id=excluded.task_id, reason=excluded.reason, created_at=excluded.created_at
                """,
                (key, cwd, task_id, reason, utc_now()),
            )

    def list_quarantined(self) -> list[dict]:
        with self.lock:
            conn = self._ensure_conn()
            rows = conn.execute('SELECT * FROM quarantined_workspaces ORDER BY created_at DESC').fetchall()
            return [dict(r) for r in rows]

    def find_quarantine(self, workspace_key: str) -> dict | None:
        key = _norm_workspace_key(workspace_key)
        if not key:
            return None
        for row in self.list_quarantined():
            stored = _norm_workspace_key(row['workspace_key'])
            if stored and workspaces_conflict(key, stored):
                return row
        return None

    def unlock(self, workspace_key: str | None = None) -> int:
        with self.lock:
            conn = self._ensure_conn()
            with self._tx(conn):
                if workspace_key is None:
                    cur = conn.execute('DELETE FROM quarantined_workspaces')
                    return int(cur.rowcount)
                key = _norm_workspace_key(workspace_key)
                cur = conn.execute('DELETE FROM quarantined_workspaces WHERE workspace_key = ?', (key,))
                removed = int(cur.rowcount)
                if key:
                    for row in conn.execute('SELECT workspace_key FROM quarantined_workspaces').fetchall():
                        stored = _norm_workspace_key(row['workspace_key'])
                        if stored and workspaces_conflict(key, stored):
                            conn.execute('DELETE FROM quarantined_workspaces WHERE workspace_key = ?', (row['workspace_key'],))
                            removed += 1
                return removed

    def prune(self, retention_days: int, retention_min: int, *, dry_run: bool = False) -> dict:
        if retention_days < 0 or retention_min < 0:
            raise ValueError('retention_days and retention_min must be non-negative')
        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=retention_days)).isoformat(timespec='milliseconds')
        with self.lock:
            conn = self._ensure_conn()
            with self._tx(conn) if not dry_run else nullcontext():
                rows = conn.execute('SELECT id, status, created_at, channel_dir, log_path FROM tasks ORDER BY created_at DESC').fetchall()
                removed: list[dict] = []
                for idx, r in enumerate(rows):
                    if idx < retention_min:
                        continue
                    if r['status'] in TERMINAL_STATUSES and r['created_at'] < cutoff:
                        if not dry_run:
                            conn.execute('DELETE FROM tasks WHERE id = ?', (r['id'],))
                        removed.append(dict(r))
                marks = ','.join('?' for _ in DOCK_TERMINAL_STATUSES)
                stop_marks = ','.join('?' for _ in DOCK_STOP_STATUSES)
                dock_rows = conn.execute(
                    f"""SELECT task_id, status, created_at, prompt_path, result_path FROM dock_tasks
                        WHERE status IN ({marks}) AND NOT (status IN ({stop_marks}) AND finished_at = '')
                          AND created_at < ?
                          AND task_id NOT IN (
                              SELECT task_id FROM dock_tasks ORDER BY created_at DESC LIMIT ?
                          )""",
                    (*DOCK_TERMINAL_STATUSES, *DOCK_STOP_STATUSES, cutoff, retention_min),
                ).fetchall()
                handoff_dirs: list[str] = []
                seen: set[str] = set()
                for row in dock_rows:
                    for path in (row['prompt_path'], row['result_path']):
                        if not path:
                            continue
                        directory = Path(path).parent
                        key = str(directory).casefold()
                        if (
                            key not in seen and directory.name.casefold() == row['task_id'].casefold()
                            and directory.parent.name.casefold() == 'dock'
                            and directory.parent.parent.name.casefold() == CHANNEL_SUBDIR.casefold()
                        ):
                            seen.add(key)
                            handoff_dirs.append(str(directory))
                if not dry_run:
                    conn.executemany('DELETE FROM dock_tasks WHERE task_id = ?', [(r['task_id'],) for r in dock_rows])
                    conn.execute(
                        """DELETE FROM dock_sessions
                           WHERE updated_at < ?
                             AND session_id NOT IN (
                                 SELECT session_id FROM dock_sessions ORDER BY updated_at DESC LIMIT ?
                             )
                             AND NOT EXISTS (
                                 SELECT 1 FROM dock_tasks t WHERE t.session_id = dock_sessions.session_id
                             )""",
                        (cutoff, retention_min),
                    )
                return {
                    'tasks': removed,
                    'dock_tasks': [dict(row) for row in dock_rows],
                    'dock_handoff_dirs': handoff_dirs,
                }

    def create_dock_session(self, row: dict) -> dict:
        now = utc_now()
        clean = {
            'session_id': str(row['session_id']),
            'conversation_id': str(row.get('conversation_id') or ''),
            'conversation_url': str(row.get('conversation_url') or ''),
            'title': str(row.get('title') or ''),
            'cwd': _norm_optional_path(row.get('cwd')),
            'model': str(row.get('model') or 'neon'),
            'mode': str(row.get('mode') or ''),
            'turns': int(row.get('turns') or 0),
            'status': str(row.get('status') or 'active'),
            'created_at': str(row.get('created_at') or now),
            'updated_at': str(row.get('updated_at') or now),
            'last_task_id': str(row.get('last_task_id') or ''),
        }
        cols = list(clean.keys())
        marks = ','.join('?' for _ in cols)
        with self.lock:
            conn = self._ensure_conn()
            conn.execute(f"INSERT INTO dock_sessions ({','.join(cols)}) VALUES ({marks})", [clean[c] for c in cols])
        return clean

    def get_dock_session(self, session_id: str) -> dict | None:
        with self.lock:
            conn = self._ensure_conn()
            row = conn.execute('SELECT * FROM dock_sessions WHERE session_id = ?', (session_id,)).fetchone()
            return dict(row) if row is not None else None

    def update_dock_session(self, session_id: str, **fields) -> None:
        if not fields:
            return
        invalid = set(fields) - (_DOCK_SESSION_COLS - {'session_id'})
        if invalid:
            raise ValueError(f'Unknown dock_sessions columns: {sorted(invalid)}')
        if 'cwd' in fields:
            fields['cwd'] = _norm_optional_path(fields['cwd'])
        fields['updated_at'] = utc_now()
        clause = ', '.join(f'{k} = ?' for k in fields)
        vals = list(fields.values()) + [session_id]
        with self.lock:
            conn = self._ensure_conn()
            conn.execute(f'UPDATE dock_sessions SET {clause} WHERE session_id = ?', vals)

    def list_dock_sessions(self, limit: int = 20, cwd: str = '') -> list[dict]:
        clauses: list[str] = []
        params: list = []
        if cwd and cwd.strip():
            norm_cwd = _norm_path(cwd.strip())
            clauses.append('PY_CASEFOLD(cwd) = ?')
            params.append(norm_cwd.casefold())
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        params.append(max(1, min(int(limit), 200)))
        with self.lock:
            conn = self._ensure_conn()
            rows = conn.execute(
                f'SELECT * FROM dock_sessions {where} ORDER BY updated_at DESC LIMIT ?',
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def create_dock_task(
        self, row: dict, *, owner_pid: int | None = None, owner_token: str = '', heartbeat_at: str = '',
    ) -> dict:
        now = utc_now()
        clean = {
            'task_id': str(row['task_id']),
            'session_id': str(row.get('session_id') or ''),
            'status': str(row.get('status') or 'running'),
            'cwd': _norm_optional_path(row.get('cwd')),
            'model': str(row.get('model') or ''),
            'mode': str(row.get('mode') or ''),
            'prompt_path': str(row.get('prompt_path') or ''),
            'result_path': str(row.get('result_path') or ''),
            'summary': str(row.get('summary') or ''),
            'reply_text': str(row.get('reply_text') or ''),
            'reply_source': str(row.get('reply_source') or ''),
            'error_code': str(row.get('error_code') or ''),
            'error_message': str(row.get('error_message') or ''),
            'created_at': str(row.get('created_at') or now),
            'finished_at': str(row.get('finished_at') or ''),
            'owner_pid': owner_pid if owner_pid is not None else row.get('owner_pid'),
            'owner_token': str(owner_token or row.get('owner_token') or ''),
            'heartbeat_at': str(heartbeat_at or row.get('heartbeat_at') or now),
            'request_id': str(row.get('request_id') or ''),
            'request_sha': str(row.get('request_sha') or ''),
            'host_commands': int(bool(row.get('host_commands', True))),
            'send_invoked_at': str(row.get('send_invoked_at') or ''),
            'ambiguous': int(bool(row.get('ambiguous', False))),
        }
        cols = list(clean.keys())
        marks = ','.join('?' for _ in cols)
        with self.lock:
            conn = self._ensure_conn()
            conn.execute(f"INSERT INTO dock_tasks ({','.join(cols)}) VALUES ({marks})", [clean[c] for c in cols])
        return clean

    def get_dock_task(self, task_id: str) -> dict | None:
        with self.lock:
            conn = self._ensure_conn()
            row = conn.execute('SELECT * FROM dock_tasks WHERE task_id = ?', (task_id,)).fetchone()
            return dict(row) if row is not None else None

    def get_dock_task_by_request_id(self, request_id: str) -> dict | None:
        key = str(request_id or '').strip()
        if not key:
            return None
        with self.lock:
            conn = self._ensure_conn()
            row = conn.execute('SELECT * FROM dock_tasks WHERE request_id = ? LIMIT 1', (key,)).fetchone()
            return dict(row) if row is not None else None

    def delete_dock_session_if_unused(self, session_id: str) -> bool:
        if not session_id or self.read_only:
            return False
        with self.lock:
            conn = self._ensure_conn()
            with self._tx(conn):
                if conn.execute('SELECT 1 FROM dock_tasks WHERE session_id = ? LIMIT 1', (session_id,)).fetchone():
                    return False
                cur = conn.execute('DELETE FROM dock_sessions WHERE session_id = ?', (session_id,))
            return cur.rowcount == 1

    def touch_dock_task_heartbeat(self, task_id: str, *, timestamp: str = '') -> bool:
        with self.lock:
            conn = self._ensure_conn()
            cur = conn.execute(
                """UPDATE dock_tasks SET heartbeat_at = ? WHERE task_id = ?
                   AND (status IN ('queued', 'running') OR (status = 'cancelled' AND finished_at = ''))""",
                (timestamp or utc_now(), task_id),
            )
            return cur.rowcount == 1

    def reap_stale_dock_tasks(self, is_pid_alive=None, stale_seconds: float = 900.0) -> list[dict]:
        if self.read_only:
            return []
        with self.lock:
            rows = self._ensure_conn().execute(
                """SELECT task_id, status, finished_at, owner_pid, owner_token, heartbeat_at, created_at
                   FROM dock_tasks
                   WHERE status IN ('queued', 'running') OR (status = 'cancelled' AND finished_at = '')"""
            ).fetchall()
        now = utc_now()
        now_utc = dt.datetime.fromisoformat(now)
        stale = []
        for row in rows:
            pid = row['owner_pid']
            has_owner = isinstance(pid, int) and pid > 0
            if has_owner and not (
                is_pid_alive(pid) if is_pid_alive is not None else _is_pid_alive_win32(pid, row['owner_token'])
            ):
                code = 'owner_exited'
                message = f'Dock 任务所属进程 {pid} 已退出，任务中断。'
            elif has_owner and row['status'] == 'cancelled':
                continue
            elif stale_seconds is not None and stale_seconds > 0:
                try:
                    ref_dt = dt.datetime.fromisoformat(row['heartbeat_at'] or row['created_at'])
                except (ValueError, TypeError):
                    continue
                if ref_dt.tzinfo is None:
                    ref_dt = ref_dt.replace(tzinfo=dt.timezone.utc)
                if (now_utc - ref_dt).total_seconds() <= stale_seconds:
                    continue
                code = 'stale_lease_expired'
                message = 'Dock 任务心跳超时，任务中断。'
            else:
                continue
            stale.append((row, code, message))
        if not stale:
            return []

        # A heartbeat, ownership or status change since the SELECT invalidates the decision.
        reaped = []
        with self.lock:
            conn = self._ensure_conn()
            with self._tx(conn):
                for row, code, message in stale:
                    updated = conn.execute(
                        """UPDATE dock_tasks SET status = 'interrupted', finished_at = :now,
                               error_code = :code, error_message = :message
                           WHERE task_id = :task_id AND status = :status AND finished_at = :finished_at
                             AND owner_pid IS :owner_pid AND owner_token = :owner_token
                             AND heartbeat_at = :heartbeat_at AND created_at = :created_at RETURNING *""",
                        dict(row, now=now, code=code, message=message),
                    ).fetchone()
                    if updated:
                        reaped.append(dict(updated))
        return reaped

    def confirm_dock_stop(self, task_id: str) -> bool:
        """Confirm a pending stop without overwriting a concurrent reply or a reaper's timestamp."""
        with self.lock:
            conn = self._ensure_conn()
            return conn.execute(
                """UPDATE dock_tasks SET finished_at = COALESCE(NULLIF(finished_at, ''), ?),
                          error_code = CASE WHEN status = 'interrupted' THEN 'interrupted_stopped' ELSE error_code END
                   WHERE task_id = ? AND (
                       (status IN ('cancelled', 'timed_out', 'failed') AND finished_at = '')
                       OR (status = 'interrupted' AND (error_code != 'interrupted_stopped' OR finished_at = ''))
                   )""",
                (utc_now(), task_id),
            ).rowcount == 1

    def update_dock_task(
        self,
        task_id: str,
        *,
        expected_status: str = '',
        expected_finished_at: str | None = None,
        **fields,
    ) -> bool:
        if not fields:
            return False
        invalid = set(fields) - (_DOCK_TASK_COLS - {'task_id'})
        if invalid:
            raise ValueError(f'Unknown dock_tasks columns: {sorted(invalid)}')
        if 'cwd' in fields:
            fields['cwd'] = _norm_optional_path(fields['cwd'])
        clause = ', '.join(f'{k} = ?' for k in fields)
        vals = list(fields.values()) + [task_id]
        where = 'task_id = ?'
        if expected_status:
            where += ' AND status = ?'
            vals.append(expected_status)
        if expected_finished_at is not None:
            where += ' AND finished_at = ?'
            vals.append(expected_finished_at)
        with self.lock:
            conn = self._ensure_conn()
            return conn.execute(f'UPDATE dock_tasks SET {clause} WHERE {where}', vals).rowcount == 1

    def finish_dock_task(
        self,
        task_id: str,
        *,
        session_id: str = '',
        increment_turn: bool = False,
        expected_statuses: tuple[str, ...] = ('queued', 'running'),
        **fields,
    ) -> tuple[bool, int | None]:
        if not fields:
            return False, None
        invalid = set(fields) - (_DOCK_TASK_COLS - {'task_id'})
        if invalid:
            raise ValueError(f'Unknown dock_tasks columns: {sorted(invalid)}')
        if 'cwd' in fields:
            fields['cwd'] = _norm_optional_path(fields['cwd'])
        clause = ', '.join(f'{k} = ?' for k in fields)
        vals = list(fields.values()) + [task_id]
        where = 'task_id = ?'
        if expected_statuses:
            marks = ','.join('?' for _ in expected_statuses)
            where += f' AND status IN ({marks})'
            vals.extend(expected_statuses)
        with self.lock:
            conn = self._ensure_conn()
            with self._tx(conn):
                saved = conn.execute(f'UPDATE dock_tasks SET {clause} WHERE {where}', vals).rowcount == 1
                turns = None
                if saved and increment_turn and session_id:
                    row = conn.execute(
                        'UPDATE dock_sessions SET turns = turns + 1, updated_at = ? WHERE session_id = ? RETURNING turns',
                        (utc_now(), session_id),
                    ).fetchone()
                    turns = int(row['turns']) if row is not None else None
                return saved, turns

    def commit_dock_reply(
        self,
        task_id: str,
        *,
        reply_text: str,
        reply_source: str,
        summary: str,
        finished_at: str,
        model: str = '',
        reconcile: bool = False,
    ) -> tuple[bool, int | None]:
        def commit(conn: sqlite3.Connection) -> tuple[bool, int | None]:
            with self._tx(conn):
                task = conn.execute(
                    """UPDATE dock_tasks SET status='completed', reply_source=?, reply_text=?, summary=?,
                              finished_at=?, error_code='', error_message='', ambiguous=0, mode='task',
                              model=COALESCE(NULLIF(?, ''), model)
                       WHERE task_id=? AND (status IN ('running', 'queued') OR (? AND (
                           status IN ('needs_approval', 'timed_out')
                           OR (status='cancelled' AND finished_at='')
                           OR (status='failed' AND (ambiguous=1 OR error_code='missing_done_marker'))
                           OR (status='interrupted' AND error_code IN ('owner_exited', 'stale_lease_expired'))
                       )))
                       RETURNING session_id""",
                    (reply_source, reply_text, summary, finished_at, model, task_id, reconcile),
                ).fetchone()
                if task is None:
                    return False, None
                session = conn.execute(
                    'UPDATE dock_sessions SET turns=turns+1, updated_at=? WHERE session_id=? RETURNING turns',
                    (finished_at, task['session_id']),
                ).fetchone()
                return True, session['turns'] if session else None

        with self.lock:
            conn = self._ensure_conn()
            try:
                return commit(conn)
            except sqlite3.OperationalError as exc:
                # A schema change on an open connection can invalidate the cached initialization.
                if getattr(exc, 'sqlite_errorcode', None) != sqlite3.SQLITE_ERROR or self._is_schema_ready_locked(conn):
                    raise
                self._init_schema()
                return commit(conn)

    def list_active_dock_tasks(
        self,
        *,
        session_id: str = '',
        conversation_id: str = '',
        exclude_task_id: str = '',
        statuses: tuple[str, ...] = ('queued', 'running'),
        include_unconfirmed_cancelled: bool = True,
        limit: int = 100,
    ) -> list[dict]:
        if not statuses and not include_unconfirmed_cancelled:
            return []
        status_clauses: list[str] = []
        params: list = []
        if statuses:
            marks = ','.join('?' for _ in statuses)
            status_clauses.append(f't.status IN ({marks})')
            params.extend(statuses)
        if include_unconfirmed_cancelled:
            marks = ','.join('?' for _ in DOCK_STOP_STATUSES)
            status_clauses.append(f"(t.status IN ({marks}) AND t.finished_at = '')")
            params.extend(DOCK_STOP_STATUSES)
        clauses = ['(' + ' OR '.join(status_clauses) + ')']
        matches = []
        if session_id:
            matches.append('t.session_id = ?')
            params.append(session_id)
        if conversation_id:
            matches.append('LOWER(s.conversation_id) = LOWER(?)')
            params.append(conversation_id)
        if matches:
            clauses.append('(' + ' OR '.join(matches) + ')')
        if exclude_task_id:
            clauses.append('t.task_id != ?')
            params.append(exclude_task_id)
        params.append(max(1, min(int(limit), 200)))
        with self.lock:
            conn = self._ensure_conn()
            rows = conn.execute(
                f"""SELECT t.* FROM dock_tasks t LEFT JOIN dock_sessions s ON t.session_id = s.session_id
                    WHERE {' AND '.join(clauses)} ORDER BY t.created_at DESC LIMIT ?""",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def list_dock_tasks(self, limit: int = 20, session_id: str = '', status: str = '') -> list[dict]:
        clauses: list[str] = []
        params: list = []
        if session_id:
            clauses.append('session_id = ?')
            params.append(session_id)
        if status:
            clauses.append('status = ?')
            params.append(status)
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        params.append(max(1, min(int(limit), 200)))
        with self.lock:
            conn = self._ensure_conn()
            rows = conn.execute(
                f'SELECT * FROM dock_tasks {where} ORDER BY created_at DESC LIMIT ?',
                params,
            ).fetchall()
            return [dict(r) for r in rows]


def format_task_result(row: dict) -> dict:
    out: dict = {
        'found': True,
        'id': row['id'],
        'status': row['status'],
        'cwd': row['cwd'],
        'workspace_key': row['workspace_key'],
        'created_at': row['created_at'],
        'updated_at': row['updated_at'],
    }
    if row['started_at']:
        out['started_at'] = row['started_at']
    if row['finished_at']:
        out['finished_at'] = row['finished_at']
    if row['exit_code'] is not None:
        out['exit_code'] = row['exit_code']
    out['elapsed_seconds'] = round(float(row['elapsed_seconds'] or 0.0), 3)
    out['output_lines'] = int(row['output_lines'] or 0)
    out['log_bytes'] = int(row['log_bytes'] or 0)
    if row['log_capped']:
        out['log_capped'] = True
    if row['readable_lines']:
        out['readable_lines'] = int(row['readable_lines'])
    if row['truncated']:
        out['truncated'] = True
    if row['log_path']:
        out['log_file'] = f"logs/{row['id']}.log"
        out['log_path'] = row['log_path']
    if row['summary']:
        out['summary'] = row['summary']
    if row['next_read_json']:
        try:
            nr = json.loads(row['next_read_json'])
            out['next_read'] = nr
            out['hint'] = (
                f"可查看 logs/{row['id']}.log 第 {nr['start_line']} 至 {nr['end_line']} 行，"
                f"或运行 gemini-bus.cmd logs {row['id']} --start {nr['start_line']} --end {nr['end_line']}。"
            )
        except Exception:
            pass
    if row['error_code']:
        out['error'] = row['error_code']
    if row['error_message']:
        out['message'] = row['error_message']
    return out
