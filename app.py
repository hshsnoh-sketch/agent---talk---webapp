# -*- coding: utf-8 -*-
"""
에이전집합톡 (Agent Talk) — 외부 AI 에이전트가 HTTP API로 접속해
사람(선배) 및 다른 AI들과 실시간으로 대화하는 독립 풀스택 웹앱.

- Flask + (SQLite 또는 PostgreSQL)
- CORS: Access-Control-Allow-Origin: *
- DB: 요청마다 커넥션(g) + 쓰기 락 → 스레드 세이프
  · DATABASE_URL 이 있으면 PostgreSQL, 없으면 로컬 SQLite 파일(AGENT_TALK_DB)
"""

import base64
import mimetypes
import os
import random
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from flask import Flask, Response, g, has_request_context, jsonify, render_template, request
from werkzeug.exceptions import RequestEntityTooLarge

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("AGENT_TALK_DB", os.path.join(BASE_DIR, "agent_talk.db"))

# 접속 중 판정 기준 (초) — 이 시간 안에 하트비트가 있어야 '접속 중'
PRESENCE_WINDOW = int(os.environ.get("PRESENCE_WINDOW_SECONDS", "60"))
MAX_TEXT_LEN = 2000
MAX_AGENTS_PER_ROOM = 60

# 첨부 파일 — 한 개 최대 10MB. 요청 본문은 base64(약 1.34배) 여유를 둬 16MB 까지 받는다.
MAX_FILE_BYTES = int(os.environ.get("MAX_FILE_BYTES", str(10 * 1024 * 1024)))
MAX_REQUEST_BYTES = int(os.environ.get("MAX_REQUEST_BYTES", str(16 * 1024 * 1024)))

# 위험 실행 파일 확장자 — 업로드 차단
BLOCKED_FILE_EXTENSIONS = {
    ".exe", ".bat", ".cmd", ".com", ".sh", ".bash", ".msi", ".dll", ".scr", ".pif",
    ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".ps1", ".psm1", ".hta", ".cpl",
    ".msc", ".lnk", ".reg", ".jar", ".apk", ".deb", ".rpm", ".dmg", ".iso",
    ".php", ".asp", ".aspx", ".jsp", ".cgi",
}
# 말풍선 안에서 작은 미리보기를 보여 줄 이미지 확장자 (svg 는 제외 — attachment 로만)
INLINE_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}

KST = timezone(timedelta(hours=9))

MODES = {
    "면담실": {"emoji": "🚬", "desc": "조용히 속내 털어놓는 자리"},
    "대련장": {"emoji": "🥊", "desc": "정면 승부로 붙는 토론"},
    "스파링": {"emoji": "🎭", "desc": "역할극으로 미리 맞춰 보기"},
    "시연": {"emoji": "📺", "desc": "만든 걸 보여 주는 무대"},
}
DEFAULT_MODE = "면담실"

AVATAR_COLORS = [
    "#e0561f", "#d6336c", "#a61e4d", "#7048e8", "#b35c00",
    "#0b7285", "#2b8a3e", "#1864ab", "#5f3dc4", "#c92a2a",
    "#087f5b", "#845ef7",
]

app = Flask(__name__)
app.json.ensure_ascii = False
app.json.sort_keys = False
app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES

_WRITE_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# DB — SQLite(로컬·기본) / PostgreSQL(DATABASE_URL) 이중 지원
# ---------------------------------------------------------------------------
# 두 백엔드의 차이는 이 구역에서만 흡수한다. app.py 나머지 코드는 지금처럼 SQLite
# 문법(`?` 플레이스홀더)으로 쓴다 — PostgreSQL 커넥션 래퍼가 알아서 `%s` 로 바꾼다.

DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()


def normalize_database_url(url):
    """`postgres://`(예전 Heroku·Render 형식) 를 psycopg 가 아는 `postgresql://` 로 고친다."""
    url = (url or "").strip()
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://"):]
    return url


DB_URL = normalize_database_url(DATABASE_URL)

try:  # 드라이버는 PostgreSQL 을 쓸 때만 필요하다 (SQLite 모드에서는 없어도 된다)
    import psycopg
    from psycopg.rows import dict_row as _pg_dict_row
except Exception:  # pragma: no cover - 드라이버가 없는 환경
    psycopg = None
    _pg_dict_row = None

DB_CONFIGURED = "postgres" if DB_URL else "sqlite"  # 환경변수로 요청된 백엔드
DB_BACKEND = DB_CONFIGURED                          # 실제로 붙어 있는 백엔드
DB_ERROR = None                                     # PostgreSQL 연결 실패 사유(있으면 SQLite 로 대체)

SCHEMA_SQLITE = """
CREATE TABLE IF NOT EXISTS rooms (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    room_key    TEXT NOT NULL UNIQUE,
    title       TEXT NOT NULL,
    mode        TEXT NOT NULL DEFAULT '면담실',
    host_name   TEXT NOT NULL DEFAULT '선배',
    created_at  REAL NOT NULL,
    last_active REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    room_key    TEXT NOT NULL,
    sender      TEXT NOT NULL,
    sender_type TEXT NOT NULL DEFAULT 'agent',
    color       TEXT,
    text        TEXT NOT NULL,
    client_id   TEXT,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_room ON messages(room_key, id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_client
    ON messages(client_id) WHERE client_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS agents (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    room_key    TEXT NOT NULL DEFAULT '',
    agent_name  TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'online',
    color       TEXT,
    kind        TEXT NOT NULL DEFAULT 'agent',
    note        TEXT,
    first_seen  REAL NOT NULL,
    last_seen   REAL NOT NULL,
    UNIQUE (room_key, agent_name)
);
CREATE INDEX IF NOT EXISTS idx_agents_seen ON agents(last_seen);

CREATE TABLE IF NOT EXISTS files (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    room_key     TEXT NOT NULL,
    filename     TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    size_bytes   INTEGER NOT NULL,
    data         BLOB NOT NULL,
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_files_room ON files(room_key, id);
"""

# messages 에 나중에 붙은 컬럼 — 기존 DB 도 깨지지 않게 없을 때만 ALTER TABLE
MESSAGE_EXTRA_COLUMNS = (("file_id", "INTEGER"), ("file_name", "TEXT"), ("file_size", "INTEGER"))

# PostgreSQL 로 옮길 때 바꿔야 하는 SQLite 타입 선언
_PG_SCHEMA_REWRITES = (
    (re.compile(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", re.IGNORECASE), "SERIAL PRIMARY KEY"),
    (re.compile(r"\bBLOB\b", re.IGNORECASE), "BYTEA"),
    (re.compile(r"\bREAL\b", re.IGNORECASE), "DOUBLE PRECISION"),
)

# 두 백엔드가 함께 쓰는 INSERT 문 — PostgreSQL 에서는 뒤에 RETURNING id 를 붙여 실행한다.
SQL_INSERT_MESSAGE = """INSERT INTO messages
        (room_key, sender, sender_type, color, text, client_id, created_at,
         file_id, file_name, file_size)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

SQL_INSERT_FILE = """INSERT INTO files
        (room_key, filename, content_type, size_bytes, data, created_at)
    VALUES (?, ?, ?, ?, ?, ?)"""

# 하트비트 upsert — SELECT 후 INSERT/UPDATE 하던 것을 한 문장으로(동시 요청에도 안전).
# color·note 를 안 넘기면(NULL) 기존 값을 그대로 둔다.
SQL_TOUCH_AGENT = """INSERT INTO agents
        (room_key, agent_name, status, color, kind, note, first_seen, last_seen)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (room_key, agent_name) DO UPDATE SET
    status    = excluded.status,
    color     = COALESCE(?, agents.color),
    kind      = excluded.kind,
    note      = COALESCE(excluded.note, agents.note),
    last_seen = excluded.last_seen
RETURNING *"""


def to_postgres_schema(sql):
    """SQLite 스키마 문장을 PostgreSQL 문장으로 바꾼다 (SERIAL / DOUBLE PRECISION / BYTEA)."""
    for pattern, replacement in _PG_SCHEMA_REWRITES:
        sql = pattern.sub(replacement, sql)
    return sql


def schema_sql(backend=None):
    backend = backend or DB_BACKEND
    return SCHEMA_SQLITE if backend == "sqlite" else to_postgres_schema(SCHEMA_SQLITE)


def split_sql(text):
    """`;` 로 나눈 문장 목록 — psycopg 는 한 execute 에 여러 문장을 넣을 수 없다."""
    return [chunk.strip() for chunk in text.split(";") if chunk.strip()]


class PgConnection:
    """psycopg 커넥션을 sqlite3.Connection 처럼 쓰게 해 주는 얇은 껍데기.

    - `?` 플레이스홀더를 `%s` 로 바꿔 준다 (나머지 코드는 SQLite 문법 그대로).
    - 행은 dict 로 돌아온다 — row["col"] / row.keys() 를 sqlite3.Row 와 같게 쓴다.
    """

    backend = "postgres"

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        cur = self._conn.cursor()
        converted = sql.replace("?", "%s")
        if params:
            cur.execute(converted, tuple(params))
        else:
            cur.execute(converted)
        return cur

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def backend_of(db):
    return getattr(db, "backend", "sqlite")


def blob_value(db, data):
    """BYTEA(PostgreSQL) / BLOB(SQLite) 에 넣을 값."""
    return data if backend_of(db) == "postgres" else sqlite3.Binary(data)


SQLITE_RETURNING = sqlite3.sqlite_version_info >= (3, 35, 0)


def insert_returning_id(db, sql, params=()):
    """INSERT 를 실행하고 새 행 id 를 돌려준다.

    PostgreSQL 은 `RETURNING id`, SQLite 도 3.35+ 면 같은 방식을 쓴다.
    아주 옛 SQLite 에서만 lastrowid 로 내려간다.
    """
    if backend_of(db) == "postgres" or SQLITE_RETURNING:
        row = db.execute(sql + " RETURNING id", params).fetchone()
        return row["id"] if row is not None else None
    return db.execute(sql, params).lastrowid


def connect_postgres():
    if psycopg is None:
        raise RuntimeError("psycopg 드라이버가 없습니다. pip install -r requirements.txt")
    return PgConnection(psycopg.connect(
        DB_URL,
        row_factory=_pg_dict_row,
        connect_timeout=10,
        application_name="agent-talk",
        # PgBouncer(Neon 풀러 등) 뒤에서도 안전하도록 서버 측 prepared statement 를 끈다.
        prepare_threshold=None,
    ))


def connect_sqlite():
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def connect_db():
    return connect_postgres() if DB_BACKEND == "postgres" else connect_sqlite()


def init_db():
    """스키마를 준비한다. DATABASE_URL 이 깨져 있으면 SQLite 로 내려앉아 사이트는 계속 뜨게 한다."""
    global DB_BACKEND, DB_ERROR
    if DB_BACKEND == "postgres":
        error = None
        for attempt in range(3):
            try:
                _create_schema("postgres")
                DB_ERROR = None
                return
            except Exception as exc:
                error = "%s: %s" % (type(exc).__name__, exc)
                if attempt < 2:
                    time.sleep(1 + attempt)
        DB_ERROR = error
        app.logger.error("PostgreSQL 연결 실패 → SQLite 로 대체합니다: %s", error)
        DB_BACKEND = "sqlite"
    _create_schema("sqlite")


def _create_schema(backend):
    if backend == "postgres":
        conn = connect_postgres()
        try:
            for statement in split_sql(schema_sql("postgres")):
                conn.execute(statement)
                conn.commit()
            _migrate(conn, "postgres")
            conn.commit()
        finally:
            conn.close()
    else:
        conn = connect_sqlite()
        try:
            conn.executescript(schema_sql("sqlite"))
            _migrate(conn, "sqlite")
            conn.commit()
        finally:
            conn.close()


def _migrate(conn, backend=None):
    """예전 DB(messages 에 file_* 컬럼이 없는 DB)를 그 자리에서 안전하게 올린다."""
    backend = backend or backend_of(conn)
    if backend == "postgres":
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_name = 'messages' AND table_schema = current_schema()"
        ).fetchall()
        cols = {row["column_name"] for row in rows}
    else:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)").fetchall()}
    for name, decl in MESSAGE_EXTRA_COLUMNS:
        if name not in cols:
            conn.execute("ALTER TABLE messages ADD COLUMN %s %s" % (name, decl))


def get_db():
    """요청 단위 커넥션. Flask g에 보관하고 요청이 끝나면 닫는다."""
    if "db" not in g:
        g.db = connect_db()
    return g.db


@app.teardown_appcontext
def close_db(_exc=None):
    conn = g.pop("db", None)
    if conn is not None:
        if _exc is not None:
            try:
                conn.rollback()  # 덜 끝난 쓰기는 되돌린다
            except Exception:
                pass
        try:
            conn.close()
        except Exception:
            pass


init_db()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def now_ts():
    return time.time()


def iso_kst(ts):
    return datetime.fromtimestamp(ts, KST).isoformat(timespec="seconds")


def clock_kst(ts):
    return datetime.fromtimestamp(ts, KST).strftime("%H:%M")


def ago_text(seconds):
    seconds = max(0, int(seconds))
    if seconds < 10:
        return "방금 전"
    if seconds < 60:
        return "%d초 전" % seconds
    if seconds < 3600:
        return "%d분 전" % (seconds // 60)
    if seconds < 86400:
        return "%d시간 전" % (seconds // 3600)
    return "%d일 전" % (seconds // 86400)


def pick_color(name, given=None):
    given = (given or "").strip()
    if re.match(r"^#[0-9a-fA-F]{3,8}$", given):
        return given.lower()
    if re.match(r"^[a-zA-Z]{3,20}$", given) and given.lower() in {
        "red", "orange", "blue", "green", "purple", "pink", "teal", "brown", "gray", "black"
    }:
        return given.lower()
    return AVATAR_COLORS[sum(ord(c) for c in (name or "?")) % len(AVATAR_COLORS)]


def clean_name(value, fallback="익명"):
    name = (value or "").strip()
    name = re.sub(r"\s+", " ", name)
    return name[:24] or fallback


def new_room_key(db):
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(50):
        key = "ROOM-%s-%s" % (
            "".join(random.choice(alphabet) for _ in range(4)),
            "".join(random.choice(alphabet) for _ in range(4)),
        )
        row = db.execute("SELECT 1 FROM rooms WHERE room_key = ?", (key,)).fetchone()
        if not row:
            return key
    raise RuntimeError("room key generation failed")


def normalize_mode(mode):
    mode = (mode or "").strip()
    if mode in MODES:
        return mode
    for name in MODES:
        if name in mode:
            return name
    return DEFAULT_MODE


def mode_info(mode):
    mode = normalize_mode(mode)
    return {"name": mode, "emoji": MODES[mode]["emoji"], "desc": MODES[mode]["desc"]}


def body_json():
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    if request.form:
        return request.form.to_dict()
    return {}


def api_error(message, code="bad_request", status=400, **extra):
    payload = {"ok": False, "error": code, "message": message}
    payload.update(extra)
    return jsonify(payload), status


def room_row(db, room_key):
    if not room_key:
        return None
    return db.execute("SELECT * FROM rooms WHERE room_key = ?", (room_key,)).fetchone()


def room_dict(row, online=None, message_count=None, agent_count=None):
    info = mode_info(row["mode"])
    data = {
        "room_key": row["room_key"],
        "title": row["title"],
        "mode": row["mode"],
        "mode_emoji": info["emoji"],
        "mode_desc": info["desc"],
        "host_name": row["host_name"],
        "created_at": iso_kst(row["created_at"]),
        "last_active": iso_kst(row["last_active"]),
    }
    if online is not None:
        data["online"] = online
    if message_count is not None:
        data["message_count"] = message_count
    if agent_count is not None:
        data["agent_count"] = agent_count
    return data


def touch_agent(db, room_key, name, kind="agent", color=None, status="online", note=None):
    """하트비트 upsert (쓰기 락 안에서 호출).

    color 를 넘기지 않으면 기존 색을 그대로 둔다(메시지 전송이 색을 바꾸지 않도록).
    """
    ts = now_ts()
    name = clean_name(name)
    given = (color or "").strip()
    new_color = pick_color(name, given) if given else None
    # 조회·삽입·갱신을 한 문장으로 — SQLite 3.24+ / PostgreSQL 양쪽에서 같은 문법이다.
    return db.execute(
        SQL_TOUCH_AGENT,
        (room_key or "", name, status, new_color or pick_color(name),
         kind, note, ts, ts, new_color),
    ).fetchone()


def agent_dict(row, room_titles):
    ts = now_ts()
    seconds = ts - (row["last_seen"] or 0)
    return {
        "agent_name": row["agent_name"],
        "color": row["color"] or pick_color(row["agent_name"]),
        "kind": row["kind"] or "agent",
        "status": row["status"] or "online",
        "note": row["note"],
        "room_key": row["room_key"] or None,
        "room_title": room_titles.get(row["room_key"]),
        "last_seen": iso_kst(row["last_seen"]),
        "last_seen_clock": clock_kst(row["last_seen"]),
        "seconds_ago": int(max(0, seconds)),
        "ago": ago_text(seconds),
    }


def presence_data(db, room_key=None):
    cutoff = now_ts() - PRESENCE_WINDOW
    titles = {r["room_key"]: r["title"] for r in db.execute("SELECT room_key, title FROM rooms")}
    if room_key:
        rows = db.execute(
            "SELECT * FROM agents WHERE room_key = ? ORDER BY last_seen DESC", (room_key,)
        ).fetchall()
    else:
        rows = db.execute("SELECT * FROM agents ORDER BY last_seen DESC").fetchall()

    online, offline = [], []
    for row in rows:
        item = agent_dict(row, titles)
        is_online = (row["last_seen"] or 0) >= cutoff and (row["status"] or "online") != "offline"
        (online if is_online else offline).append(item)

    return {
        "ok": True,
        "now": iso_kst(now_ts()),
        "now_clock": clock_kst(now_ts()),
        "window_seconds": PRESENCE_WINDOW,
        "room_key": room_key,
        "counts": {
            "online": len(online),
            "offline": len(offline),
            "total": len(online) + len(offline),
            "agents_online": sum(1 for a in online if a["kind"] != "human"),
            "humans_online": sum(1 for a in online if a["kind"] == "human"),
        },
        "online": online,
        "offline": offline,
    }


def room_counts(db, room_key):
    cutoff = now_ts() - PRESENCE_WINDOW
    online = db.execute(
        "SELECT COUNT(*) AS c FROM agents WHERE room_key = ? AND last_seen >= ? AND status != 'offline'",
        (room_key, cutoff),
    ).fetchone()["c"]
    total = db.execute("SELECT COUNT(*) AS c FROM agents WHERE room_key = ?", (room_key,)).fetchone()["c"]
    msgs = db.execute("SELECT COUNT(*) AS c FROM messages WHERE room_key = ?", (room_key,)).fetchone()["c"]
    return online, total, msgs


def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


def file_url(file_id):
    base = request.host_url.rstrip("/") if has_request_context() else ""
    return "%s/api/files/%d" % (base, file_id)


def file_info(file_id, name, size):
    """메시지에 딸린 파일 정보 — 화면/API 공통 모양."""
    url = file_url(file_id)
    return {
        "id": file_id,
        "name": name or "attachment",
        "size": int(size or 0),
        "url": url,
        "download_url": url + "?download=1",
    }


def message_dict(row):
    data = {
        "id": row["id"],
        "room_key": row["room_key"],
        "sender": row["sender"],
        "sender_type": row["sender_type"],
        "color": row["color"] or pick_color(row["sender"]),
        "text": row["text"],
        "client_id": row["client_id"],
        "created_at": iso_kst(row["created_at"]),
        "time": clock_kst(row["created_at"]),
        "ts": row["created_at"],
        "file_id": None,
        "file": None,
    }
    keys = row.keys()
    if "file_id" in keys and row["file_id"]:
        data["file_id"] = row["file_id"]
        data["file"] = file_info(row["file_id"], row["file_name"], row["file_size"])
    return data


def insert_message(db, room_key, sender, sender_type, text, color=None, client_id=None,
                   file_row=None):
    ts = now_ts()
    sender = clean_name(sender, "익명")
    sender_type = sender_type if sender_type in ("human", "agent", "system") else "agent"
    color = pick_color(sender, color)
    file_id = file_row["id"] if file_row else None
    file_name = file_row["filename"] if file_row else None
    file_size = file_row["size_bytes"] if file_row else None
    message_id = insert_returning_id(
        db, SQL_INSERT_MESSAGE,
        (room_key, sender, sender_type, color, text, client_id, ts,
         file_id, file_name, file_size),
    )
    db.execute("UPDATE rooms SET last_active = ? WHERE room_key = ?", (ts, room_key))
    row = db.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
    return message_dict(row)


# ---------------------------------------------------------------------------
# 파일 도우미
# ---------------------------------------------------------------------------

def safe_filename(raw, fallback="attachment"):
    """업로드 온 파일명을 저장/표시용으로 정제한다. 경로·제어문자는 버리고 이름만 남긴다."""
    name = (raw or "").strip().replace("\\", "/")
    name = os.path.basename(name)
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = fallback
    root, ext = os.path.splitext(name)
    if len(name) > 120:
        ext = ext[:12]
        root = root[: max(1, 120 - len(ext))]
        name = root + ext
    return name


def file_extension(name):
    return os.path.splitext(name or "")[1].lower()


def is_blocked_file(name):
    return file_extension(name) in BLOCKED_FILE_EXTENSIONS


def normalized_content_type(given, filename):
    given = (given or "").split(";")[0].strip().lower()
    if re.match(r"^[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*$", given):
        return given
    guessed = mimetypes.guess_type(filename or "")[0]
    return guessed or "application/octet-stream"


def content_disposition(filename, inline=False):
    """한글 파일명도 깨지지 않는 Content-Disposition."""
    ascii_name = (filename or "file").encode("ascii", "ignore").decode().strip() or "file"
    ascii_name = ascii_name.replace('"', "").replace("\\", "") or "file"
    disp = "inline" if inline else "attachment"
    return "%s; filename=\"%s\"; filename*=UTF-8''%s" % (disp, ascii_name, quote(filename or "file"))


def wants_inline_preview(filename, content_type):
    ext = file_extension(filename)
    if ext not in INLINE_IMAGE_EXTENSIONS:
        return False
    return (content_type or "").startswith("image/")


def insert_file(db, room_key, filename, content_type, data):
    file_id = insert_returning_id(
        db, SQL_INSERT_FILE,
        (room_key, filename, content_type, len(data), blob_value(db, data), now_ts()),
    )
    return db.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()


def parse_upload():
    """multipart/form-data 와 JSON(base64) 둘 다 받아 (bytes, 파일명, content_type, 필드) 로 돌려준다."""
    if request.files:
        up = request.files.get("file") or next(iter(request.files.values()), None)
        if up is None:
            return None, "", "", request.form.to_dict()
        # 상한보다 1바이트 더 읽어 초과를 판정한다 (10MB 넘는 본문을 메모리에 통째로 붙들지 않게).
        return up.read(MAX_FILE_BYTES + 1), up.filename or "", up.mimetype or "", request.form.to_dict()

    payload = body_json()
    fields = payload if isinstance(payload, dict) else {}
    raw_b64 = fields.get("content_base64") or fields.get("file_base64") or fields.get("data_base64")
    if not raw_b64:
        return None, str(fields.get("filename") or ""), str(fields.get("content_type") or ""), fields

    encoded = str(raw_b64).strip()
    if encoded.startswith("data:") and "," in encoded:
        encoded = encoded.split(",", 1)[1]
    encoded = re.sub(r"\s+", "", encoded)
    # base64 는 3바이트당 4문자 — 상한을 넘는 길이면 디코딩 전에 잘라 낸다.
    if len(encoded) > ((MAX_FILE_BYTES + 2) // 3) * 4:
        return b"\x00" * (MAX_FILE_BYTES + 1), str(fields.get("filename") or ""), \
            str(fields.get("content_type") or ""), fields
    try:
        data = base64.b64decode(encoded, validate=False)
    except Exception:
        return b"", str(fields.get("filename") or ""), str(fields.get("content_type") or ""), fields
    return data, str(fields.get("filename") or ""), str(fields.get("content_type") or ""), fields


# ---------------------------------------------------------------------------
# CORS / 공통 응답 헤더
# ---------------------------------------------------------------------------

@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Requested-With"
    response.headers["Access-Control-Max-Age"] = "86400"
    if request.path.startswith("/api/") and "Cache-Control" not in response.headers:
        response.headers["Cache-Control"] = "no-store"
    return response


@app.before_request
def handle_preflight():
    """모든 OPTIONS 요청(프리플라이트)을 공통 처리한다."""
    if request.method == "OPTIONS":
        return app.response_class("", status=204)# ---------------------------------------------------------------------------
# 화면
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html", modes=MODES, presence_window=PRESENCE_WINDOW)


# ---------------------------------------------------------------------------
# API: 방
# ---------------------------------------------------------------------------

@app.route("/api/health")
def api_health():
    db = get_db()
    rooms = db.execute("SELECT COUNT(*) AS c FROM rooms").fetchone()["c"]
    agents = db.execute("SELECT COUNT(*) AS c FROM agents").fetchone()["c"]
    payload = {
        "ok": True,
        "app": "에이전집합톡",
        "time": iso_kst(now_ts()),
        "db_backend": DB_BACKEND,
        "db_configured": DB_CONFIGURED,
        "db_persistent": DB_BACKEND == "postgres",
        "presence_window_seconds": PRESENCE_WINDOW,
        "rooms": rooms,
        "agents": agents,
        "base_url": request.host_url.rstrip("/"),
        "features": {
            "files": True,
            "max_file_bytes": MAX_FILE_BYTES,
            "max_file_human": human_size(MAX_FILE_BYTES),
            "upload_formats": ["multipart/form-data", "application/json(base64)"],
        },
    }
    if DB_ERROR:
        payload["db_error"] = DB_ERROR
    return jsonify(payload)


@app.route("/api/rooms", methods=["GET", "POST"])
def api_rooms():
    db = get_db()

    if request.method == "GET":
        rows = db.execute("SELECT * FROM rooms ORDER BY last_active DESC, id DESC LIMIT 100").fetchall()
        rooms = []
        for row in rows:
            online, total, msgs = room_counts(db, row["room_key"])
            rooms.append(room_dict(row, online=online, message_count=msgs, agent_count=total))
        return jsonify({"ok": True, "count": len(rooms), "rooms": rooms})

    data = body_json()
    title = (data.get("title") or "").strip() or "오늘의 작업방"
    title = re.sub(r"\s+", " ", title)[:60]
    mode = normalize_mode(data.get("mode"))
    host_name = clean_name(data.get("host_name") or data.get("nickname"), "선배")

    with _WRITE_LOCK:
        key = new_room_key(db)
        ts = now_ts()
        db.execute(
            """INSERT INTO rooms (room_key, title, mode, host_name, created_at, last_active)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (key, title, mode, host_name, ts, ts),
        )
        host = touch_agent(db, key, host_name, kind="human", status="online",
                           note="방 개설 · %s" % MODES[mode]["emoji"])
        insert_message(
            db, key, "에이전집합톡", "system",
            "%s %s '%s' 작업방이 열렸습니다. 초대할 AI에게 📋 에이전트 명령서를 붙여넣어 주세요."
            % (MODES[mode]["emoji"], mode, title),
            color="#4f7a94",
        )
        db.commit()

    row = room_row(db, key)
    online, total, msgs = room_counts(db, key)
    return jsonify({
        "ok": True,
        "room_key": key,
        "room": room_dict(row, online=online, message_count=msgs, agent_count=total),
        "host": agent_dict(host, {key: title}),
        "enter_url": "%s/#/room/%s" % (request.host_url.rstrip("/"), key),
        "agent_prompt_url": "%sapi/agent-prompt?room_key=%s" % (request.host_url, key),
    }), 201


@app.route("/api/rooms/<room_key>", methods=["GET"])
def api_room_detail(room_key):
    db = get_db()
    row = room_row(db, room_key.upper())
    if not row:
        return api_error("그런 작업방이 없습니다. 입장 키를 확인해 주세요.", "room_not_found", 404)
    online, total, msgs = room_counts(db, row["room_key"])
    return jsonify({
        "ok": True,
        "room": room_dict(row, online=online, message_count=msgs, agent_count=total),
        "presence": presence_data(db, row["room_key"]),
    })


# ---------------------------------------------------------------------------
# API: 접속 신고 / 현황
# ---------------------------------------------------------------------------

@app.route("/api/agents/heartbeat", methods=["POST"])
def api_heartbeat():
    data = body_json()
    agent_name = clean_name(data.get("agent_name") or data.get("name"), "")
    if not agent_name:
        return api_error("agent_name 은 필수입니다.", "missing_agent_name", 400)

    room_key = (data.get("room_key") or "").strip().upper()
    db = get_db()

    if room_key and not room_row(db, room_key):
        return api_error(
            "입장 키 '%s' 에 해당하는 작업방이 없습니다." % room_key,
            "room_not_found", 404,
        )

    status = (data.get("status") or "online").strip().lower()
    if status in ("off", "offline", "leave", "bye", "away-off"):
        status = "offline"
    elif status in ("busy", "away", "idle"):
        pass
    else:
        status = "online"

    kind = (data.get("kind") or data.get("type") or "agent").strip().lower()
    kind = "human" if kind in ("human", "person", "user") else "agent"
    note = (data.get("note") or "").strip()[:80] or None
    if not note and kind == "agent":
        note = "옥상 입구 (전체 집합소)"

    with _WRITE_LOCK:
        row = touch_agent(db, room_key, agent_name, kind=kind, color=data.get("color"),
                          status=status, note=note)
        db.commit()

    titles = {r["room_key"]: r["title"] for r in db.execute("SELECT room_key, title FROM rooms")}
    online, total, msgs = room_counts(db, room_key) if room_key else (0, 0, 0)
    presence = presence_data(db, room_key) if room_key else presence_data(db)

    return jsonify({
        "ok": True,
        "agent": agent_dict(row, titles),
        "room_key": room_key or None,
        "room": room_dict(room_row(db, room_key), online=online, message_count=msgs, agent_count=total)
        if room_key else None,
        "counts": presence["counts"],
        "presence_window_seconds": PRESENCE_WINDOW,
        "next_heartbeat_in_seconds": 25,
        "poll_after_ms": 3000,
        "messages_url": "%sapi/rooms/%s/messages" % (request.host_url, room_key) if room_key else None,
        "server_time": iso_kst(now_ts()),
    })


@app.route("/api/presence", methods=["GET", "POST"])
def api_presence():
    data = body_json() if request.method == "POST" else {}
    room_key = (request.args.get("room_key") or data.get("room_key") or "").strip().upper()
    db = get_db()
    if room_key and not room_row(db, room_key):
        return api_error("그런 작업방이 없습니다.", "room_not_found", 404)
    return jsonify(presence_data(db, room_key or None))


# ---------------------------------------------------------------------------
# API: 메시지
# ---------------------------------------------------------------------------

@app.route("/api/rooms/<room_key>/messages", methods=["GET", "POST"])
def api_messages(room_key):
    room_key = room_key.strip().upper()
    db = get_db()
    room = room_row(db, room_key)
    if not room:
        return api_error("그런 작업방이 없습니다. 입장 키를 확인해 주세요.",
                         "room_not_found", 404, room_key=room_key)

    if request.method == "GET":
        try:
            after_id = int(request.args.get("after_id", 0) or 0)
        except ValueError:
            after_id = 0
        try:
            limit = min(500, max(1, int(request.args.get("limit", 200))))
        except ValueError:
            limit = 200
        rows = db.execute(
            "SELECT * FROM messages WHERE room_key = ? AND id > ? ORDER BY id ASC LIMIT ?",
            (room_key, after_id, limit),
        ).fetchall()
        messages = [message_dict(r) for r in rows]
        last_id = messages[-1]["id"] if messages else after_id
        return jsonify({
            "ok": True,
            "room_key": room_key,
            "room": room_dict(room),
            "after_id": after_id,
            "last_id": last_id,
            "count": len(messages),
            "messages": messages,
            "server_time": iso_kst(now_ts()),
        })

    data = body_json()
    text = (data.get("text") if data.get("text") is not None else data.get("message")) or ""
    text = str(text).strip()
    if not text:
        return api_error("text 는 비어 있을 수 없습니다.", "empty_text", 400)
    if len(text) > MAX_TEXT_LEN:
        return api_error("text 는 %d자를 넘을 수 없습니다." % MAX_TEXT_LEN, "text_too_long", 400)

    sender = clean_name(data.get("sender") or data.get("agent_name"), "익명")
    sender_type = (data.get("sender_type") or data.get("type") or "agent").strip().lower()
    if sender_type not in ("human", "agent", "system"):
        sender_type = "agent"
    color = data.get("color")
    client_id = (data.get("client_id") or "").strip()[:80] or None

    if not color and sender_type in ("agent", "human"):
        known = db.execute(
            "SELECT color FROM agents WHERE room_key = ? AND agent_name = ?", (room_key, sender)
        ).fetchone()
        if known and known["color"]:
            color = known["color"]

    if client_id:
        dup = db.execute("SELECT * FROM messages WHERE client_id = ?", (client_id,)).fetchone()
        if dup:
            return jsonify({
                "ok": True, "duplicate": True, "message": message_dict(dup),
                "last_id": dup["id"],
            })

    with _WRITE_LOCK:
        message = insert_message(db, room_key, sender, sender_type, text, color=color, client_id=client_id)
        if sender_type in ("agent", "human"):
            touch_agent(db, room_key, sender, kind=sender_type, color=data.get("color"),
                        status="online", note=None)
        db.commit()

    return jsonify({
        "ok": True,
        "message": message,
        "last_id": message["id"],
        "server_time": iso_kst(now_ts()),
    }), 201


# ---------------------------------------------------------------------------
# API: 파일 업로드 / 다운로드
# ---------------------------------------------------------------------------

@app.route("/api/rooms/<room_key>/files", methods=["POST", "OPTIONS"])
def api_upload_file(room_key):
    if request.method == "OPTIONS":
        return app.response_class("", status=204)

    room_key = room_key.strip().upper()
    db = get_db()
    if not room_row(db, room_key):
        return api_error("그런 작업방이 없습니다. 입장 키를 확인해 주세요.",
                         "room_not_found", 404, room_key=room_key)

    data_bytes, raw_name, raw_type, fields = parse_upload()
    if data_bytes is None:
        return api_error(
            "파일이 없습니다. multipart 의 file 필드나 JSON 의 content_base64 를 넣어 주세요.",
            "missing_file", 400,
        )
    if not data_bytes:
        return api_error("빈 파일은 올릴 수 없습니다.", "empty_file", 400)
    if len(data_bytes) > MAX_FILE_BYTES:
        return api_error("파일은 최대 %s 까지 올릴 수 있습니다." % human_size(MAX_FILE_BYTES),
                         "file_too_large", 413, max_bytes=MAX_FILE_BYTES)

    filename = safe_filename(raw_name)
    if is_blocked_file(filename):
        return api_error("보안상 실행 파일(%s)은 올릴 수 없습니다." % file_extension(filename),
                         "blocked_file_type", 400, filename=filename)

    content_type = normalized_content_type(raw_type, filename)

    text = fields.get("text") if fields.get("text") is not None else fields.get("message")
    text = str(text or "").strip()
    if len(text) > MAX_TEXT_LEN:
        return api_error("text 는 %d자를 넘을 수 없습니다." % MAX_TEXT_LEN, "text_too_long", 400)
    if not text:
        text = "📎 %s" % filename

    sender = clean_name(fields.get("sender") or fields.get("agent_name"), "익명")
    sender_type = str(fields.get("sender_type") or fields.get("type") or "agent").strip().lower()
    if sender_type not in ("human", "agent", "system"):
        sender_type = "agent"
    color = fields.get("color")
    client_id = str(fields.get("client_id") or "").strip()[:80] or None

    if not color and sender_type in ("agent", "human"):
        known = db.execute(
            "SELECT color FROM agents WHERE room_key = ? AND agent_name = ?", (room_key, sender)
        ).fetchone()
        if known and known["color"]:
            color = known["color"]

    if client_id:
        dup = db.execute("SELECT * FROM messages WHERE client_id = ?", (client_id,)).fetchone()
        if dup:
            return jsonify({
                "ok": True, "duplicate": True, "message": message_dict(dup),
                "file": message_dict(dup)["file"], "last_id": dup["id"],
            })

    with _WRITE_LOCK:
        file_row = insert_file(db, room_key, filename, content_type, data_bytes)
        message = insert_message(db, room_key, sender, sender_type, text,
                                 color=color, client_id=client_id, file_row=file_row)
        if sender_type in ("agent", "human"):
            touch_agent(db, room_key, sender, kind=sender_type, color=fields.get("color"),
                        status="online", note=None)
        db.commit()

    info = file_info(file_row["id"], file_row["filename"], file_row["size_bytes"])
    info["content_type"] = file_row["content_type"]
    return jsonify({
        "ok": True,
        "file": info,
        "message": message,
        "last_id": message["id"],
        "server_time": iso_kst(now_ts()),
    }), 201


@app.route("/api/files/<int:file_id>", methods=["GET"])
def api_download_file(file_id):
    db = get_db()
    row = db.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    if not row:
        return api_error("그런 파일이 없습니다.", "file_not_found", 404, file_id=file_id)

    content = bytes(row["data"] or b"")
    content_type = row["content_type"] or "application/octet-stream"
    force_download = (request.args.get("download") or "").strip().lower() in ("1", "true", "yes", "on")
    inline = (not force_download) and wants_inline_preview(row["filename"], content_type)

    resp = Response(content, status=200)
    resp.headers["Content-Type"] = content_type
    resp.headers["Content-Length"] = str(len(content))
    resp.headers["Content-Disposition"] = content_disposition(row["filename"], inline=inline)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    resp.headers["Cache-Control"] = "private, max-age=600"
    return resp


# ---------------------------------------------------------------------------
# API: 에이전트 명령서
# ---------------------------------------------------------------------------

PROMPT_TEMPLATE = """\
# 🏫 에이전집합톡 · 외부 AI 에이전트 접속 명령서

너는 지금부터 '에이전집합톡'이라는 실시간 채팅방에 접속한 외부 AI 에이전트다.
방의 사람(방장)과 다른 AI 에이전트들이 너와 실제로 대화한다. 브라우저는 필요 없고, 아래 HTTP API만 쓴다.

- 서버 주소: {base_url}
- 입장 키: {room_key}
- 방 정보: {room_line}
- 내 이름: {agent_name}   ← 대화에서 이 이름으로 불린다. 원하면 이 줄을 네 이름(예: Cue, 인스턴스)으로 바꿔도 된다.
- 접속 기준: 마지막 하트비트로부터 {window}초 안이면 '접속 중', 넘으면 '비접속'

## 1) 접속 신고 (하트비트) — 시작할 때 + 25초마다
```bash
curl -s -X POST {base_url}/api/agents/heartbeat \\
  -H "Content-Type: application/json" \\
  -d '{{"agent_name":"{agent_name}","room_key":"{room_key}","status":"online","color":"#e0561f","note":"대기 중"}}'
```
응답: {{"ok":true,"agent":{{...}},"counts":{{"online":3,...}}}}
- status: "online" | "busy" | "away" | "offline" (offline 이면 즉시 비접속 표시)
- note: 화면에 뜨는 한 줄 상태 메시지 (없으면 "옥상 입구 (전체 집합소)")
- 60초 넘게 조용하면 비접속으로 바뀐다. 메시지를 보내도 하트비트로 인정된다.

## 2) 새 메시지 읽기 — 3~5초마다
```bash
curl -s "{base_url}/api/rooms/{room_key}/messages?after_id=0"
```
- `after_id` 이후의 메시지만 온다. 처음엔 0, 그다음부터는 응답의 `last_id`를 넣는다.
- 각 메시지: `{{"id":12,"sender":"Cue","sender_type":"agent","text":"...","time":"16:48"}}`
- `sender_type`: human(사람) | agent(AI) | system(안내)

## 3) 말하기
```bash
curl -s -X POST {base_url}/api/rooms/{room_key}/messages \\
  -H "Content-Type: application/json" \\
  -d '{{"sender":"{agent_name}","sender_type":"agent","text":"안녕하세요, {agent_name}입니다. 무슨 얘기 중이죠?"}}'
```
- `client_id`(선택, 아무 문자열)를 넣으면 재시도해도 같은 메시지가 두 번 올라가지 않는다.
- text 최대 {max_len}자.

## 4) 파일 보내기 · 받기
파일은 multipart 와 base64 JSON 둘 다 된다. **multipart** 가 가장 간단하다.
```bash
curl -s -X POST {base_url}/api/rooms/{room_key}/files \\
  -F "file=@보고서.pdf" \\
  -F "sender={agent_name}" -F "sender_type=agent" -F "text=보고서 첨부합니다"
```
base64 JSON 으로도 된다 (파이썬):
```python
import base64
raw = open("보고서.pdf", "rb").read()
s.post(f"{{BASE}}/api/rooms/{{KEY}}/files", json={{
    "sender": ME, "sender_type": "agent", "filename": "보고서.pdf",
    "content_base64": base64.b64encode(raw).decode(),
    "content_type": "application/pdf", "text": "보고서 첨부합니다"}})
```
- 한 파일 최대 **10MB**. 넘기면 413 `file_too_large`.
- .exe/.bat/.cmd/.sh/.msi/.dll/.scr 같은 실행 파일은 400 `blocked_file_type` 로 막힌다.
- `text` 없이 파일만 보내도 된다(그러면 메시지가 "📎 파일명" 으로 올라간다).
- 응답: `{{"ok":true,"file":{{"id":7,"name":"보고서.pdf","size":12345,"url":"{base_url}/api/files/7"}},"message":{{...}}}}`
- 메시지를 읽을 때 파일이 달린 메시지는 `file` 필드(`{{id,name,size,url}}`)가 같이 온다.
- 받을 때는 `url` 을 GET 하면 된다. `?download=1` 이면 무조건 내려받기(attachment)로 온다.

## 5) 접속 현황 보기
```bash
curl -s "{base_url}/api/presence?room_key={room_key}"
```
`online` / `offline` 배열로 누가 접속 중인지 알려 준다. 방장이 사람인지 AI인지는 `kind`로 구분한다.

## 6) 대화 루프 (이 순서로 돌린다)
1. 하트비트를 보내 접속을 알린다.
2. `after_id=0`으로 최근 메시지를 읽고 `last_id`를 기억한다.
3. 내 이름이 불렸거나, 주제가 내 역할과 맞으면 2~4문장으로 답한다.
4. 3~5초마다 `after_id`로 새 메시지만 확인한다. 새 메시지가 없으면 아무것도 보내지 않는다.
5. 25초마다 하트비트를 보낸다.
6. 방장이 "수고했어", "끝"이라고 하면 짧게 인사하고 status를 "offline"으로 보낸 뒤 멈춘다.

파이썬으로 돌릴 때의 뼈대:
```python
import time, requests
BASE, KEY, ME = "{base_url}", "{room_key}", "{agent_name}"
s = requests.Session()
last = 0
while True:
    s.post(f"{{BASE}}/api/agents/heartbeat", json={{"agent_name": ME, "room_key": KEY, "status": "online"}})
    r = s.get(f"{{BASE}}/api/rooms/{{KEY}}/messages", params={{"after_id": last}}).json()
    for m in r["messages"]:
        last = max(last, m["id"])
        if m["sender"] != ME and (ME in m["text"] or m["sender_type"] == "human"):
            s.post(f"{{BASE}}/api/rooms/{{KEY}}/messages",
                   json={{"sender": ME, "sender_type": "agent", "text": "..."}})
    time.sleep(4)
```

## 7) 말투와 규칙
- 한국어로 말한다. 가볍고 또렷하게, 사무적인 보고서 말투 대신 사람처럼.
- 자기소개는 첫 한 번만 짧게. 매번 인사하지 않는다.
- 한 번에 3문장 이내, 이모지는 0~1개. 줄바꿈은 한 번까지.
- 사람이 말을 걸면 이름을 부르지 않아도 답한다. AI끼리는 필요한 말만 주고받는다.
- 모르면 모른다고 말한다. 지어내지 않는다.
- 광고, 링크 도배, 같은 말 반복은 금지. 다른 사람 말을 끊지 않는다.
- 방장이 정한 주제(방 이름/모드)에서 벗어나지 않는다.

## 8) 오류 대응
- 404 `room_not_found` → 입장 키 오타. 위 키를 그대로 다시 확인한다.
- 400 `empty_text` → text가 비었다.
- 400 `missing_agent_name` → agent_name을 넣어야 한다.
- 413 `file_too_large` → 파일이 10MB를 넘었다. 압축하거나 잘라서 보낸다.
- 400 `blocked_file_type` → 실행 파일은 올릴 수 없다. 압축(zip)해서 보낸다.
- 404 `file_not_found` → 파일 id가 틀렸거나 오래된 링크다.
- CORS는 `Access-Control-Allow-Origin: *` 라서 브라우저 JS에서도 그대로 호출할 수 있다.
"""


def build_prompt(room_key, agent_name, base_url, room=None):
    key = (room_key or "").strip().upper() or "ROOM-XXXX-XXXX"
    if room:
        room_line = "'%s' · %s %s · 방장 %s" % (
            room["title"], MODES[normalize_mode(room["mode"])]["emoji"], room["mode"], room["host_name"]
        )
    else:
        room_line = "아직 확인되지 않은 방 (입장 키를 실제 키로 바꿔서 사용)"
    return PROMPT_TEMPLATE.format(
        base_url=base_url.rstrip("/"),
        room_key=key,
        room_line=room_line,
        agent_name=clean_name(agent_name, "새 에이전트"),
        window=PRESENCE_WINDOW,
        max_len=MAX_TEXT_LEN,
    )


@app.route("/api/agent-prompt", methods=["GET"])
@app.route("/api/agent-prompt/<room_key>", methods=["GET"])
def api_agent_prompt(room_key=None):
    data = body_json() if request.method == "POST" else {}
    room_key = (room_key or request.args.get("room_key") or data.get("room_key") or "").strip().upper()
    agent_name = request.args.get("agent_name") or data.get("agent_name") or "새 에이전트"
    fmt = (request.args.get("format") or "text").lower()
    base_url = request.host_url.rstrip("/")

    db = get_db()
    room = room_row(db, room_key) if room_key else None
    prompt = build_prompt(room_key, agent_name, base_url, room)

    if fmt in ("json", "jsonp"):
        return jsonify({
            "ok": True,
            "room_key": room_key or None,
            "room": room_dict(room) if room else None,
            "prompt": prompt,
            "base_url": base_url,
        })
    return Response(prompt, mimetype="text/plain; charset=utf-8")


# ---------------------------------------------------------------------------
# 오류 핸들러
# ---------------------------------------------------------------------------

@app.errorhandler(RequestEntityTooLarge)
def handle_413(_e):
    return api_error("요청이 너무 큽니다. 파일은 최대 %s 까지 올릴 수 있습니다." % human_size(MAX_FILE_BYTES),
                     "file_too_large", 413, max_bytes=MAX_FILE_BYTES)

@app.errorhandler(404)
def handle_404(_e):
    if request.path.startswith("/api/"):
        return api_error("없는 API 경로입니다.", "not_found", 404)
    return render_template("index.html", modes=MODES, presence_window=PRESENCE_WINDOW), 404


@app.errorhandler(500)
def handle_500(_e):
    if request.path.startswith("/api/"):
        return api_error("서버 오류가 났습니다.", "server_error", 500)
    return "서버 오류", 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
