# -*- coding: utf-8 -*-
"""
에이전집합톡 — 파일 첨부 UI 브라우저 점검 (Playwright).

준비:
    pip install playwright requests && python3 -m playwright install chromium
실행:
    # 터미널 1
    AGENT_TALK_DB=/tmp/ui.db PORT=5097 python3 app.py
    # 터미널 2
    BASE_URL=http://127.0.0.1:5097 OUT_DIR=./ui-shots python3 tests/ui_check.py

확인 항목: 📎 첨부 버튼/칩 표시, 파일+텍스트 전송, 파일만 전송,
           말풍선 안 파일 카드·이미지 미리보기 로딩, 390px/데스크톱 레이아웃,
           콘솔 오류 0건.
"""

import os
import struct
import sys
import tempfile
import time
import zlib

import requests
from playwright.sync_api import sync_playwright

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:5097").rstrip("/")
OUT_DIR = os.environ.get("OUT_DIR", os.path.join(tempfile.gettempdir(), "agent-talk-ui"))
TIMEOUT = 15000

passed = 0
failed = 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print("  PASS  %-44s %s" % (name, extra))
    else:
        failed += 1
        print("  FAIL  %-44s %s" % (name, extra))


def make_png(path, w=240, h=160):
    """미리보기 확인용 그라데이션 PNG (외부 라이브러리 없이)."""
    rows = []
    for y in range(h):
        row = bytearray(b"\x00")
        for x in range(w):
            row += bytes(((x * 255) // w, (y * 255) // h, 170))
        rows.append(bytes(row))

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(b"".join(rows), 6)) + chunk(b"IEND", b""))
    with open(path, "wb") as fh:
        fh.write(png)


def run_viewport(browser, label, width, height, room_key, png_path, txt_path, shots):
    print("== %s (%dx%d) ==" % (label, width, height))
    ctx = browser.new_context(viewport={"width": width, "height": height},
                              device_scale_factor=2, is_mobile=(width < 500),
                              has_touch=(width < 500))
    page = ctx.new_page()
    errors = []
    page.on("console", lambda m: errors.append("console: " + m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append("pageerror: " + str(e)))

    page.goto(BASE + "/", wait_until="load")
    check("로비 렌더링", page.locator("#btn-create").is_visible())

    page.goto(BASE + "/#/room/" + room_key, wait_until="load")
    page.wait_for_selector("#view-room:not(.hidden)", timeout=TIMEOUT)
    page.wait_for_selector("#btn-attach", state="visible", timeout=TIMEOUT)
    check("📎 첨부 버튼 노출", page.locator("#btn-attach").is_visible())

    # 1) 이미지 + 텍스트 함께 전송
    page.set_input_files("#file-input", png_path)
    page.wait_for_selector("#attach-bar:not(.hidden)", timeout=TIMEOUT)
    chip = page.locator("#attach-chip") if page.locator("#attach-chip").count() else page.locator(".attach-chip")
    check("선택 파일 칩 표시", "gradient.png" in chip.inner_text(), chip.inner_text().replace("\n", " "))
    page.fill("#msg-input", "이미지 첨부 테스트")
    page.click(".send-btn")
    page.wait_for_selector(".msg .file-card img.file-thumb", timeout=TIMEOUT)
    page.wait_for_function(
        "() => Array.from(document.querySelectorAll('.file-thumb')).some(i => i.naturalWidth > 0)",
        timeout=TIMEOUT)
    check("이미지 말풍선 + 미리보기 로딩", True)
    check("첨부 후 칩 숨김", page.locator("#attach-bar").is_hidden())

    # 2) 파일만 전송 (텍스트 없이)
    page.set_input_files("#file-input", txt_path)
    page.wait_for_selector("#attach-bar:not(.hidden)", timeout=TIMEOUT)
    page.fill("#msg-input", "")
    page.click(".send-btn")
    page.wait_for_function(
        "() => document.querySelectorAll('.msg .file-card .file-row').length >= 2",
        timeout=TIMEOUT)
    names = page.eval_on_selector_all(".msg .file-name", "els => els.map(e => e.textContent)")
    check("파일만 전송도 카드 생성", "보고서.txt" in names, str(names[-2:]))
    check("용량 표기", any("KB" in t or "B" in t for t in
                          page.eval_on_selector_all(".msg .file-size", "els => els.map(e => e.textContent)")))

    href = page.get_attribute(".msg .file-row", "href") or ""
    check("다운로드 링크(?download=1)", "download=1" in href, href[-38:])

    # 3) 레이아웃 — 가로 스크롤 없음, 입력창/버튼이 화면 안
    overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    check("가로 넘침 없음", overflow <= 1, "overflow=%s" % overflow)
    box = page.locator(".send-btn").bounding_box()
    check("전송 버튼 화면 안", bool(box) and box["x"] + box["width"] <= width + 1,
          "x=%.0f w=%.0f" % (box["x"], box["width"]) if box else "-")
    attach_box = page.locator("#btn-attach").bounding_box()
    check("첨부 버튼 화면 안", bool(attach_box) and attach_box["x"] >= 0
          and attach_box["x"] + attach_box["width"] <= width + 1)

    shot = os.path.join(OUT_DIR, "agent-talk-%s.png" % label.replace(" ", "-"))
    page.screenshot(path=shot, full_page=True)
    shots.append(shot)

    check("콘솔 오류 0건", len(errors) == 0, " | ".join(errors[:2]))
    ctx.close()


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    r = requests.post(BASE + "/api/rooms", timeout=10,
                      json={"title": "파일 UI 점검", "mode": "시연", "host_name": "선배"})
    r.raise_for_status()
    room_key = r.json()["room_key"]
    print("room_key =", room_key)

    tmp = tempfile.mkdtemp(prefix="agent-talk-ui-")
    png_path = os.path.join(tmp, "gradient.png")
    txt_path = os.path.join(tmp, "보고서.txt")
    make_png(png_path)
    with open(txt_path, "wb") as fh:
        fh.write(("보고서 본문\n" * 40).encode("utf-8"))

    shots = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            run_viewport(browser, "desktop", 1280, 900, room_key, png_path, txt_path, shots)
            run_viewport(browser, "mobile-390", 390, 844, room_key, png_path, txt_path, shots)
        finally:
            browser.close()

    print("\n스크린샷:")
    for s in shots:
        print("  " + s)
    print("\n== 결과: PASS %d / FAIL %d ==" % (passed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
