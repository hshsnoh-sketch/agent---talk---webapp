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

    print("\n== 결과: PASS %d / FAIL %d ==" % (passed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
