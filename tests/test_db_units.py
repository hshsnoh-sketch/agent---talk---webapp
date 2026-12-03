# -*- coding: utf-8 -*-
"""
에이전집합톡 DB 이중 지원 단위 테스트 (PostgreSQL 서버 없이 실행).

사용법:
    python3 tests/test_db_units.py

검사 항목:
  · DATABASE_URL 정규화 (postgres:// → postgresql://)
  · SQLite 스키마는 그대로 / PostgreSQL 스키마는 SERIAL·DOUBLE PRECISION·BYTEA
  · PostgreSQL 문법 검사 — pglast(실제 PG 파서)가 있으면 문법까지, 없으면 건너뜀
  · `?` → `%s` 플레이스홀더 변환, `INSERT ... RETURNING id` 헬퍼
  · SQLite 에서 새 SQL(ON CONFLICT ... RETURNING)이 실제로 도는지
  · Flask 앱이 SQLite 모드에서 뜨고 /api/health 가 db_backend 를 알려 주는지
  · DATABASE_URL 이 잘못됐을 때 SQLite 로 대체되는지 (별도 프로세스에서)
"""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

TMPDIR = tempfile.mkdtemp(prefix="agent-talk-units-")
os.environ.pop("DATABASE_URL", None)  # 이 프로세스는 SQLite 모드로 검사한다
os.environ["AGENT_TALK_DB"] = os.path.join(TMPDIR, "unit.db")

import app  # noqa: E402  (환경변수를 먼저 세팅해야 해서 import 를 뒤로 미룬다)

passed = 0
failed = 0
skipped = 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print("  PASS  %-52s %s" % (name, extra))
    else:
        failed += 1
        print("  FAIL  %-52s %s" % (name, extra))


def skip(name, why=""):
    global skipped
    skipped += 1
    print("  SKIP  %-52s %s" % (name, why))


# ---------------------------------------------------------------------------
# 가짜 psycopg 커넥션 — 실제로 붙지 않고 무엇이 실행되는지만 본다
# ---------------------------------------------------------------------------

class FakeCursor:
    def __init__(self):
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        return {"id": 42}

    def fetchall(self):
        return []


class FakePsycopgConnection:
    def __init__(self):
        self.cursors = []

    def cursor(self):
        cur = FakeCursor()
        self.cursors.append(cur)
        return cur

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def main():
    print("== 1. DATABASE_URL 정규화 ==")
    check("postgres:// → postgresql://",
          app.normalize_database_url("postgres://user:pw@host:5432/db")
          == "postgresql://user:pw@host:5432/db")
    check("postgresql:// 그대로",
          app.normalize_database_url("postgresql://user:pw@host/db?sslmode=require")
          == "postgresql://user:pw@host/db?sslmode=require")
    check("앞뒤 공백 제거",
          app.normalize_database_url("  postgres://host/db  ") == "postgresql://host/db")
    check("빈 값/None → 빈 문자열",
          app.normalize_database_url("") == "" and app.normalize_database_url(None) == "")
    check("드라이버 임포트", app.psycopg is not None and app._pg_dict_row is not None,
          "psycopg %s" % getattr(app.psycopg, "__version__", "?"))

    print("== 2. 스키마 변환 ==")
    sqlite_schema = app.schema_sql("sqlite")
    pg_schema = app.schema_sql("postgres")
    check("SQLite 스키마는 그대로",
          "AUTOINCREMENT" in sqlite_schema and "BLOB NOT NULL" in sqlite_schema
          and "REAL NOT NULL" in sqlite_schema)
    check("PG: 테이블 4개",
          all(("CREATE TABLE IF NOT EXISTS " + t) in pg_schema
              for t in ("rooms", "messages", "agents", "files")))
    check("PG: SERIAL PRIMARY KEY ×4", pg_schema.count("SERIAL PRIMARY KEY") == 4,
          "count=%d" % pg_schema.count("SERIAL PRIMARY KEY"))
    check("PG: DOUBLE PRECISION", "DOUBLE PRECISION NOT NULL" in pg_schema and "REAL" not in pg_schema)
    check("PG: files.data BYTEA", "data         BYTEA NOT NULL" in pg_schema)
    check("PG: AUTOINCREMENT 제거", "AUTOINCREMENT" not in pg_schema)
    check("PG: messages(room_key, id) 인덱스", "idx_messages_room ON messages(room_key, id)" in pg_schema)
    check("PG: client_id 부분 유니크 인덱스",
          "CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_client" in pg_schema
          and "WHERE client_id IS NOT NULL" in pg_schema)
    check("PG: agents(room_key, agent_name) 유니크", "UNIQUE (room_key, agent_name)" in pg_schema)
    check("PG: idx_files_room / idx_agents_seen",
          "idx_files_room ON files(room_key, id)" in pg_schema
          and "idx_agents_seen ON agents(last_seen)" in pg_schema)
    check("PG: 문장 8개로 분리", len(app.split_sql(pg_schema)) == 8,
          "statements=%d" % len(app.split_sql(pg_schema)))

    print("== 3. PostgreSQL 문법 검사 (pglast = PG 파서) ==")
    try:
        from pglast import parse_sql
    except Exception:
        parse_sql = None
    if parse_sql is None:
        skip("PG 문법 검사", "pglast 없음 (pip install pglast)")
    else:
        bad = []
        for statement in app.split_sql(pg_schema):
            try:
                parse_sql(statement)
            except Exception as exc:
                bad.append("%s … → %s" % (statement.split("\n")[0][:40], exc))
        check("PG 스키마 문장 전부 파싱", not bad, "; ".join(bad)[:160])

        # 실제 실행되는 쿼리 문장도 PG 문법으로 확인한다 (플레이스홀더는 NULL 로 바꿔서)
        stmt_bad = []
        for label, statement in (
            ("INSERT messages", app.SQL_INSERT_MESSAGE + " RETURNING id"),
            ("INSERT files", app.SQL_INSERT_FILE + " RETURNING id"),
            ("upsert agents", app.SQL_TOUCH_AGENT),
            ("하트비트 참조", "UPDATE agents SET status = ?, last_seen = ? WHERE id = ?"),
            ("메시지 조회", "SELECT * FROM messages WHERE room_key = ? AND id > ? ORDER BY id ASC LIMIT ?"),
            ("방 목록", "SELECT * FROM rooms ORDER BY last_active DESC, id DESC LIMIT 100"),
            ("접속 현황", "SELECT COUNT(*) AS c FROM agents WHERE room_key = ? AND last_seen >= ? AND status != 'offline'"),
            ("파일 조회", "SELECT * FROM files WHERE id = ?"),
        ):
            try:
                parse_sql(statement.replace("?", "NULL"))
            except Exception as exc:
                stmt_bad.append("%s → %s" % (label, exc))
        check("PG 쿼리 문장 전부 파싱", not stmt_bad, "; ".join(stmt_bad)[:160])

    print("== 4. 플레이스홀더 변환 / RETURNING 헬퍼 (가짜 PG 커넥션) ==")
    raw = FakePsycopgConnection()
    pg = app.PgConnection(raw)
    pg.execute("SELECT * FROM rooms WHERE room_key = ? AND id > ?", ("ROOM-1", 3))
    sql, params = raw.cursors[-1].executed[-1]
    check("PgConnection.backend 표시", pg.backend == "postgres" and app.backend_of(pg) == "postgres")
    check("? → %s 변환", sql == "SELECT * FROM rooms WHERE room_key = %s AND id > %s" and "?" not in sql,
          sql)
    check("파라미터 그대로 전달", params == ("ROOM-1", 3), repr(params))
    pg.execute("SELECT 1")
    check("파라미터 없으면 params 없이 실행", raw.cursors[-1].executed[-1][1] is None)

    new_id = app.insert_returning_id(pg, "INSERT INTO messages (text) VALUES (?)", ("hi",))
    check("PG: INSERT ... RETURNING id", raw.cursors[-1].executed[-1][0].endswith("RETURNING id")
          and new_id == 42, "id=%s" % new_id)

    print("== 5. SQLite 에서 같은 SQL 이 실제로 도는지 ==")
    check("SQLite 가 RETURNING 지원", app.SQLITE_RETURNING, sqlite3.sqlite_version)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(app.schema_sql("sqlite"))
    for name, decl in app.MESSAGE_EXTRA_COLUMNS:  # 앱이 부팅 때 하는 마이그레이션과 동일
        conn.execute("ALTER TABLE messages ADD COLUMN %s %s" % (name, decl))

    key = "ROOM-TEST-0001"
    msg_id = app.insert_returning_id(
        conn, app.SQL_INSERT_MESSAGE,
        (key, "Cue", "agent", "#e0561f", "안녕", None, time.time(), None, None, None),
    )
    check("SQLite: 메시지 INSERT ... RETURNING id", msg_id == 1, "id=%s" % msg_id)
    check("blob_value: PG 는 bytes 그대로", app.blob_value(pg, b"x") == b"x")

    first = conn.execute(
        app.SQL_TOUCH_AGENT, (key, "Cue", "online", "#e0561f", "agent", "대기 중", 1.0, 1.0, "#e0561f")
    ).fetchone()
    second = conn.execute(
        app.SQL_TOUCH_AGENT, (key, "Cue", "away", None, "agent", None, 2.0, 2.0, None)
    ).fetchone()
    check("SQLite upsert: 새 에이전트", first["agent_name"] == "Cue" and first["color"] == "#e0561f")
    check("SQLite upsert: 색·메모 유지 + 상태·시각 갱신",
          second["color"] == "#e0561f" and second["note"] == "대기 중"
          and second["status"] == "away" and second["last_seen"] == 2.0,
          "%s / %s / %s" % (second["color"], second["note"], second["status"]))
    check("SQLite upsert: 같은 에이전트 행 1개",
          conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0] == 1)

    file_id = app.insert_returning_id(
        conn, app.SQL_INSERT_FILE,
        (key, "보고서.txt", "text/plain", 5, app.blob_value(conn, b"hello"), 3.0),
    )
    stored = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    check("SQLite: 파일 BLOB 왕복", bytes(stored["data"]) == b"hello" and stored["size_bytes"] == 5)

    dup_ok = True
    try:
        conn.execute(
            "INSERT INTO messages (room_key, sender, sender_type, text, client_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)", (key, "Cue", "agent", "재전송", "cid-1", time.time()),
        )
        conn.execute(
            "INSERT INTO messages (room_key, sender, sender_type, text, client_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)", (key, "Cue", "agent", "재전송", "cid-1", time.time()),
        )
        dup_ok = False
    except sqlite3.IntegrityError:
        dup_ok = True
    check("SQLite: client_id 부분 유니크 인덱스 동작", dup_ok)

    print("== 6. Flask 앱 — SQLite 모드 (test client) ==")
    client = app.app.test_client()
    r = client.get("/api/health")
    health = r.get_json()
    check("health 200", r.status_code == 200)
    check("health db_backend=sqlite",
          health["db_backend"] == "sqlite" and health["db_configured"] == "sqlite"
          and health["db_persistent"] is False,
          str({k: health.get(k) for k in ("db_backend", "db_configured", "db_persistent")}))

    r = client.post("/api/rooms", json={"title": "단위 테스트 방", "mode": "면담실", "host_name": "선배"})
    room = r.get_json()
    room_key = room.get("room_key", "")
    check("방 생성 201", r.status_code == 201 and room_key.startswith("ROOM-"), room_key)

    r = client.post("/api/rooms/%s/messages" % room_key,
                    json={"sender": "Cue", "sender_type": "agent", "text": "확인"})
    body = r.get_json()
    check("메시지 전송 201 + 정수 id",
          r.status_code == 201 and isinstance(body["message"]["id"], int),
          "id=%s" % (body.get("message") or {}).get("id"))

    r = client.post("/api/rooms/%s/messages" % room_key,
                    json={"sender": "Cue", "sender_type": "agent", "text": "확인",
                          "client_id": "unit-cid-1"})
    first_dup = r.get_json().get("message") or {}
    r = client.post("/api/rooms/%s/messages" % room_key,
                    json={"sender": "Cue", "sender_type": "agent", "text": "확인",
                          "client_id": "unit-cid-1"})
    check("client_id 중복은 duplicate",
          r.get_json().get("duplicate") is True
          and (r.get_json().get("message") or {}).get("id") == first_dup.get("id"),
          "id=%s" % first_dup.get("id"))

    r = client.post("/api/rooms/%s/files" % room_key,
                    json={"sender": "Cue", "sender_type": "agent", "filename": "메모.txt",
                          "content_type": "text/plain",
                          "content_base64": "aGVsbG8=", "text": "파일 확인"})
    uploaded = r.get_json()
    check("파일 업로드 201", r.status_code == 201 and uploaded["file"]["size"] == 5,
          str((uploaded.get("file") or {}).get("name")))
    r = client.get("/api/files/%d" % uploaded["file"]["id"])
    check("파일 다운로드 본문 일치", r.status_code == 200 and r.data == b"hello")

    r = client.get("/api/agents/heartbeat")  # GET 은 405
    check("하트비트는 POST 만", r.status_code == 405)
    r = client.post("/api/agents/heartbeat", json={"agent_name": "Cue", "room_key": room_key,
                                                   "status": "online", "color": "#e0561f"})
    check("하트비트 200 + 접속 현황", r.status_code == 200 and r.get_json()["agent"]["agent_name"] == "Cue")

    print("== 7. DATABASE_URL 이 잘못됐을 때 (별도 프로세스) ==")
    env = dict(os.environ)
    env["DATABASE_URL"] = "postgres://user:pw@127.0.0.1:1/nodb"
    env["AGENT_TALK_DB"] = os.path.join(TMPDIR, "fallback.db")
    code = (
        "import json, app\n"
        "print(json.dumps({'configured': app.DB_CONFIGURED, 'backend': app.DB_BACKEND,"
        " 'url': app.DB_URL, 'error': app.DB_ERROR or ''}))\n"
    )
    try:
        proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                              capture_output=True, text=True, timeout=120)
        last = [line for line in proc.stdout.strip().splitlines() if line.startswith("{")]
        info = json.loads(last[-1]) if last else {}
    except Exception as exc:
        info = {"error": "subprocess: %s" % exc}
    check("postgres:// 자동 보정", str(info.get("url", "")).startswith("postgresql://"),
          str(info.get("url"))[:48])
    check("연결 실패 시 SQLite 로 대체 (사이트는 뜸)",
          info.get("configured") == "postgres" and info.get("backend") == "sqlite"
          and bool(info.get("error")),
          "%s / error=%s" % (info.get("backend"), str(info.get("error"))[:60]))

    print("\n== 결과: PASS %d / FAIL %d / SKIP %d ==" % (passed, failed, skipped))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
