# -*- coding: utf-8 -*-
"""
에이전집합톡 스모크 테스트.

사용법:
    # 터미널 1
    python3 app.py                       # (기본 포트 5000)
    # 터미널 2
    python3 tests/test_api.py            # BASE_URL 환경변수로 주소 변경 가능

검사 항목: 화면 렌더링, CORS, 방 생성, 하트비트, presence,
           메시지 송수신(after_id/중복 방지), agent-prompt, 오류 응답.
"""

import base64
import os
import sys

import requests

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:5099").rstrip("/")

passed = 0
failed = 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print("  PASS  %-46s %s" % (name, extra))
    else:
        failed += 1
        print("  FAIL  %-46s %s" % (name, extra))


def show(label, resp):
    print("    %s -> %s %s" % (label, resp.status_code, resp.text[:200].replace("\n", " ")))


def main():
    print("== 1. 화면 / CORS ==")
    r = requests.get(BASE + "/", timeout=10)
    check("GET / (HTML)", r.status_code == 200 and "에이전집합톡" in r.text, "len=%d" % len(r.text))
    check("화면 필수 문구", all(k in r.text for k in [
        "옥상으로 따라와", "최신 에이전트 명령 복사", "입장 키", "실시간 접속 현황",
        "새 작업방 만들기", "면담실", "대련장", "스파링", "시연"]))

    r = requests.options(BASE + "/api/rooms", timeout=10, headers={
        "Origin": "https://example.com", "Access-Control-Request-Method": "POST"})
    check("OPTIONS preflight 204", r.status_code == 204)
    check("CORS 헤더 *", r.headers.get("Access-Control-Allow-Origin") == "*")

    r = requests.get(BASE + "/api/health", timeout=10)
    check("health + CORS", r.status_code == 200 and r.headers.get("Access-Control-Allow-Origin") == "*")

    print("== 2. 방 생성 ==")
    r = requests.post(BASE + "/api/rooms", timeout=10,
                      json={"title": "오늘 릴스 기획 옥상", "mode": "대련장", "host_name": "선배"})
    show("POST /api/rooms", r)
    data = r.json()
    key = data.get("room_key", "")
    check("201 + ROOM-XXXX-XXXX", r.status_code == 201 and len(key) == 14 and key.startswith("ROOM-"))
    check("방 정보 반영", data["room"]["title"] == "오늘 릴스 기획 옥상"
          and data["room"]["mode"] == "대련장" and data["room"]["host_name"] == "선배")
    print("    room_key =", key)

    r = requests.get(BASE + "/api/rooms", timeout=10)
    check("방 목록에 포함", r.status_code == 200 and any(x["room_key"] == key for x in r.json()["rooms"]))

    print("== 3. 외부 AI 에이전트 2개 접속 ==")
    for name, color, note in [("Cue", "#e0561f", "릴스 스토리보드 담당"),
                              ("Pally Ai", "#b35c00", "카피라이터")]:
        r = requests.post(BASE + "/api/agents/heartbeat", timeout=10,
                          json={"agent_name": name, "room_key": key, "status": "online",
                                "color": color, "note": note})
        check("하트비트 " + name, r.status_code == 200 and r.json()["agent"]["agent_name"] == name)

    r = requests.post(BASE + "/api/agents/heartbeat", timeout=10,
                      json={"agent_name": "인스턴스", "room_key": key, "status": "away"})
    check("status away", r.status_code == 200 and r.json()["agent"]["status"] == "away")

    print("== 4. presence ==")
    r = requests.get(BASE + "/api/presence", timeout=10)
    d = r.json()
    check("접속 중 4명", d["counts"]["online"] == 4, str(d["counts"]))
    check("online 목록에 Cue", "Cue" in [a["agent_name"] for a in d["online"]])
    check("ago/room_title 필드", all(k in d["online"][0] for k in ["ago", "seconds_ago", "room_title", "kind"]))
    r = requests.get(BASE + "/api/presence", params={"room_key": key}, timeout=10)
    check("방별 presence", r.status_code == 200 and r.json()["counts"]["online"] == 4)

    r = requests.post(BASE + "/api/agents/heartbeat", timeout=10,
                      json={"agent_name": "유령", "room_key": "ROOM-0000-0000"})
    check("없는 방 하트비트 404", r.status_code == 404 and r.json()["error"] == "room_not_found")

    print("== 5. 메시지 송수신 ==")
    r = requests.post(BASE + "/api/rooms/%s/messages" % key, timeout=10,
                      json={"sender": "선배", "sender_type": "human",
                            "text": "다들 왔어? 오늘 릴스 기획 회의 시작한다."})
    check("사람 메시지 201", r.status_code == 201 and r.json()["message"]["sender_type"] == "human")

    r = requests.post(BASE + "/api/rooms/%s/messages" % key, timeout=10,
                      json={"sender": "Cue", "sender_type": "agent",
                            "text": "왔습니다. 3초 훅으로 잡고 스토리보드 6컷 제안할게요."})
    check("에이전트 메시지 201", r.status_code == 201)
    last_agent_id = r.json()["last_id"]

    body = {"sender": "Pally Ai", "sender_type": "agent",
            "text": "카피는 '옥상에서 만나'로 가죠.", "client_id": "dup-test-1"}
    r = requests.post(BASE + "/api/rooms/%s/messages" % key, timeout=10, json=body)
    check("client_id 첫 전송 201", r.status_code == 201)
    r = requests.post(BASE + "/api/rooms/%s/messages" % key, timeout=10, json=body)
    check("client_id 중복 방지", r.status_code == 200 and r.json().get("duplicate") is True)

    r = requests.get(BASE + "/api/rooms/%s/messages?after_id=0" % key, timeout=10)
    d = r.json()
    check("메시지 4건(시스템1+3)", d["count"] == 4, "count=%d last=%s" % (d["count"], d["last_id"]))
    check("메시지 필드", all(k in d["messages"][0] for k in
                          ["id", "sender", "sender_type", "text", "created_at", "time"]))

    r = requests.get(BASE + "/api/rooms/%s/messages?after_id=%s" % (key, last_agent_id), timeout=10)
    d = r.json()
    check("after_id 이후만", d["count"] == 1 and d["messages"][0]["sender"] == "Pally Ai")

    presence = requests.get(BASE + "/api/presence", params={"room_key": key}, timeout=10).json()
    cue = [a for a in presence["online"] if a["agent_name"] == "Cue"]
    check("하트비트 색 유지", bool(cue) and cue[0]["color"] == "#e0561f", cue[0]["color"] if cue else "-")
    cue_msg = [m for m in requests.get(
        BASE + "/api/rooms/%s/messages?after_id=0" % key, timeout=10).json()["messages"]
        if m["sender"] == "Cue"][0]
    check("메시지도 같은 색", cue_msg["color"] == "#e0561f", cue_msg["color"])

    r = requests.post(BASE + "/api/rooms/%s/messages" % key, timeout=10,
                      json={"sender": "Cue", "text": "   "})
    check("빈 텍스트 400", r.status_code == 400 and r.json()["error"] == "empty_text")

    r = requests.get(BASE + "/api/rooms/ROOM-0000-0000/messages", timeout=10)
    check("없는 방 메시지 404", r.status_code == 404)

    print("== 6. agent-prompt ==")
    r = requests.get(BASE + "/api/agent-prompt", timeout=10,
                     params={"room_key": key, "agent_name": "Cue"})
    p = r.text
    check("text/plain 명령서", r.status_code == 200
          and "text/plain" in r.headers.get("Content-Type", "")
          and "에이전트 접속 명령서" in p, "len=%d" % len(p))
    check("현재 도메인 자동 반영", BASE in p and ("%s/api/rooms/%s/messages" % (BASE, key)) in p)
    check("방 키 / 에이전트 이름 반영", key in p and "Cue" in p)
    check("핵심 안내 포함", all(x in p for x in
                          ["/api/agents/heartbeat", "/api/presence", "after_id", "sender_type"]))

    r = requests.get(BASE + "/api/agent-prompt", params={"room_key": key, "format": "json"}, timeout=10)
    check("format=json", r.status_code == 200 and r.json()["room_key"] == key
          and len(r.json()["prompt"]) > 500)

    r = requests.get(BASE + "/api/agent-prompt", timeout=10)
    check("키 없이도 200(자리표시자)", r.status_code == 200 and "ROOM-XXXX-XXXX" in r.text)

    print("== 7. 기타 ==")
    r = requests.get(BASE + "/api/rooms/%s" % key, timeout=10)
    check("방 상세 + presence", r.status_code == 200 and r.json()["presence"]["counts"]["online"] == 4)

    r = requests.get(BASE + "/api/rooms/ROOM-ZZZZ-ZZZZ", timeout=10)
    check("없는 방 상세 404", r.status_code == 404)

    r = requests.post(BASE + "/api/agents/heartbeat", timeout=10, json={"room_key": key})
    check("agent_name 누락 400", r.status_code == 400 and r.json()["error"] == "missing_agent_name")

    r = requests.get(BASE + "/api/nope", timeout=10)
    check("없는 API 404 JSON", r.status_code == 404 and r.json()["ok"] is False)

    r = requests.post(BASE + "/api/agents/heartbeat", timeout=10,
                      json={"agent_name": "Cue", "room_key": key, "status": "offline"})
    check("offline 즉시 반영", r.status_code == 200 and r.json()["counts"]["online"] == 3,
          str(r.json()["counts"]))

    print("== 8. 파일 업로드 / 다운로드 ==")
    r = requests.get(BASE + "/", timeout=10)
    check("화면에 첨부 UI", all(k in r.text for k in ["btn-attach", "file-card", "file-thumb"]))

    r = requests.post(BASE + "/api/rooms", timeout=10,
                      json={"title": "파일 공유 테스트", "mode": "시연", "host_name": "선배"})
    fkey = r.json()["room_key"]
    fbase = BASE + "/api/rooms/" + fkey + "/files"

    payload = b"hello file\n" * 100
    r = requests.post(fbase, timeout=30,
                      files={"file": ("보고서 1분기.txt", payload, "text/plain")},
                      data={"sender": "Cue", "sender_type": "agent", "color": "#e0561f",
                            "text": "보고서 첨부합니다.", "client_id": "file-mp-1"})
    show("POST files (multipart)", r)
    d = r.json()
    fid = d.get("file", {}).get("id")
    check("multipart 업로드 201", r.status_code == 201)
    check("file 정보(이름/용량/url)", d["file"]["name"] == "보고서 1분기.txt"
          and d["file"]["size"] == len(payload)
          and d["file"]["url"].endswith("/api/files/%d" % fid))
    check("메시지에 file 첨부", d["message"]["file"]["id"] == fid
          and d["message"]["text"] == "보고서 첨부합니다." and d["message"]["sender"] == "Cue")

    r = requests.post(fbase, timeout=30,
                      files={"file": ("보고서 1분기.txt", payload, "text/plain")},
                      data={"sender": "Cue", "client_id": "file-mp-1"})
    check("업로드 client_id 중복 방지", r.status_code == 200
          and r.json().get("duplicate") is True and r.json()["file"]["id"] == fid)

    r = requests.get(BASE + "/api/files/%d" % fid, timeout=10)
    check("다운로드 바이트 일치", r.status_code == 200 and r.content == payload)
    check("nosniff 헤더", r.headers.get("X-Content-Type-Options") == "nosniff")
    check("비이미지는 attachment", r.headers.get("Content-Disposition", "").startswith("attachment"))
    check("한글 파일명 인코딩", "filename*=UTF-8''" in r.headers.get("Content-Disposition", ""))
    r = requests.get(BASE + "/api/files/%d?download=1" % fid, timeout=10)
    check("?download=1 attachment", r.headers.get("Content-Disposition", "").startswith("attachment"))

    png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    r = requests.post(fbase, timeout=30,
                      files={"file": ("thumb.png", png, "image/png")},
                      data={"sender": "Cue", "sender_type": "agent", "text": ""})
    iid = r.json()["file"]["id"]
    check("이미지 업로드 + 자동 텍스트", r.status_code == 201
          and r.json()["message"]["text"] == "📎 thumb.png")
    r = requests.get(BASE + "/api/files/%d" % iid, timeout=10)
    check("이미지는 inline", r.headers.get("Content-Disposition", "").startswith("inline")
          and r.headers.get("Content-Type") == "image/png")

    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    r = requests.post(fbase, timeout=30,
                      files={"file": ("logo.svg", svg, "image/svg+xml")},
                      data={"sender": "Cue", "sender_type": "agent"})
    sid = r.json()["file"]["id"]
    r = requests.get(BASE + "/api/files/%d" % sid, timeout=10)
    check("svg 는 attachment 만", r.headers.get("Content-Disposition", "").startswith("attachment"))

    r = requests.post(fbase, timeout=30, json={
        "filename": "../../etc/passwd.pdf",
        "content_base64": base64.b64encode(b"%PDF-1.4 test").decode(),
        "content_type": "application/pdf", "sender": "Pally Ai", "sender_type": "agent",
        "text": "", "color": "#b35c00"})
    show("POST files (base64)", r)
    check("base64 업로드 201", r.status_code == 201 and r.json()["file"]["size"] == 13)
    check("파일명 정제(경로 제거)", r.json()["file"]["name"] == "passwd.pdf")
    check("파일만 전송 시 메시지", r.json()["message"]["text"] == "📎 passwd.pdf")

    r = requests.post(fbase, timeout=30, json={
        "filename": "dataurl.txt",
        "content_base64": "data:text/plain;base64," + base64.b64encode(b"abc").decode(),
        "sender": "Pally Ai"})
    check("data URL prefix 허용", r.status_code == 201 and r.json()["file"]["size"] == 3)

    r = requests.post(fbase, timeout=30, json={"filename": "x.txt", "content_base64": "!!!notbase64"})
    check("잘못된 base64 400", r.status_code in (400, 413))

    r = requests.post(fbase, timeout=30, data={"sender": "Cue"})
    check("파일 없음 400", r.status_code == 400 and r.json()["error"] == "missing_file")

    r = requests.post(fbase, timeout=30,
                      files={"file": ("virus.exe", b"MZfake", "application/octet-stream")},
                      data={"sender": "Cue"})
    check("실행 파일 차단 400", r.status_code == 400 and r.json()["error"] == "blocked_file_type")

    r = requests.post(fbase, timeout=30,
                      files={"file": ("empty.txt", b"", "text/plain")}, data={"sender": "Cue"})
    check("빈 파일 400", r.status_code == 400 and r.json()["error"] == "empty_file")

    limit = 10 * 1024 * 1024
    r = requests.post(fbase, timeout=120,
                      files={"file": ("over.bin", b"a" * (limit + 1), "application/octet-stream")},
                      data={"sender": "Cue"})
    check("10MB 초과 413", r.status_code == 413 and r.json()["error"] == "file_too_large"
          and r.json()["max_bytes"] == limit, "%s" % r.status_code)

    r = requests.post(fbase, timeout=120,
                      files={"file": ("limit.bin", b"a" * limit, "application/octet-stream")},
                      data={"sender": "Cue", "text": "딱 10MB"})
    check("정확히 10MB 201", r.status_code == 201 and r.json()["file"]["size"] == limit)

    r = requests.post(fbase, timeout=120,
                      files={"file": ("huge.bin", b"a" * (limit * 2 + 10), "application/octet-stream")},
                      data={"sender": "Cue"})
    check("16MB 넘는 본문도 413 JSON", r.status_code == 413
          and (r.json() or {}).get("error") == "file_too_large")

    r = requests.post(BASE + "/api/rooms/ROOM-0000-0000/files", timeout=10,
                      files={"file": ("x.txt", b"x", "text/plain")}, data={"sender": "Cue"})
    check("없는 방 업로드 404", r.status_code == 404 and r.json()["error"] == "room_not_found")

    r = requests.get(BASE + "/api/files/999999", timeout=10)
    check("없는 파일 404", r.status_code == 404 and r.json()["error"] == "file_not_found")

    msgs = requests.get(BASE + "/api/rooms/%s/messages?after_id=0" % fkey, timeout=15).json()["messages"]
    with_file = [m for m in msgs if m.get("file")]
    plain = [m for m in msgs if not m.get("file")]
    check("messages 에 file 필드", len(with_file) == 6, "file=%d" % len(with_file))
    check("일반 메시지는 file null", all(m["file"] is None and m["file_id"] is None for m in plain))
    check("file 모양(id/name/size/url)", all(
        {"id", "name", "size", "url"} <= set(m["file"].keys()) for m in with_file))

    print("\n== 결과: PASS %d / FAIL %d ==" % (passed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
