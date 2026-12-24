"""Dark-theme single-page web UI and site icons for Cross-Review rooms and live SSE updates."""

from __future__ import annotations

import struct


FAVICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32" fill="none">
  <rect width="32" height="32" rx="8" fill="#101827"/>
  <rect x="1" y="1" width="30" height="30" rx="7" stroke="#283852" stroke-width="2"/>
  <path d="M8 12h13m0 0-3.5-3.5M21 12l-3.5 3.5" stroke="#58a6ff" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
  <path d="M24 20H11m0 0 3.5-3.5M11 20l3.5 3.5" stroke="#bc8cff" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
  <circle cx="24" cy="12" r="2.3" fill="#2dd4bf"/>
</svg>
"""


def _build_favicon_ico() -> bytes:
    """Build a valid 16x16 32-bit BGRA .ico binary matching the Cross-Review dark emblem."""
    w, h = 16, 16
    pixels = bytearray(w * h * 4)

    def _set_px(x: int, y: int, r: int, g: int, b: int, a: int = 255) -> None:
        if 0 <= x < w and 0 <= y < h:
            # BMP DIB inside ICO stores rows bottom-up in BGRA byte order.
            row = (h - 1) - y
            off = (row * w + x) * 4
            pixels[off : off + 4] = bytes((b, g, r, a))

    for y in range(h):
        for x in range(w):
            if (x in (0, 15) and y in (0, 15)):
                continue
            border = x in (0, 15) or y in (0, 15)
            if border:
                _set_px(x, y, 40, 56, 82)
            else:
                _set_px(x, y, 16, 24, 39)

    # Top blue right-pointing arrow (author -> reviewer) + teal ball dot
    for x in range(3, 11):
        _set_px(x, 5, 88, 166, 255)
        _set_px(x, 6, 88, 166, 255)
    _set_px(8, 3, 88, 166, 255)
    _set_px(9, 4, 88, 166, 255)
    _set_px(9, 7, 88, 166, 255)
    _set_px(8, 8, 88, 166, 255)
    for dx in (12, 13):
        for dy in (5, 6):
            _set_px(dx, dy, 45, 212, 191)

    # Bottom purple left-pointing arrow (reviewer -> author)
    for x in range(5, 13):
        _set_px(x, 10, 188, 140, 255)
        _set_px(x, 11, 188, 140, 255)
    _set_px(7, 8, 188, 140, 255)
    _set_px(6, 9, 188, 140, 255)
    _set_px(6, 12, 188, 140, 255)
    _set_px(7, 13, 188, 140, 255)

    and_mask = bytes(4 * h)  # 16 bits padded to 32-bit DWORD per row
    bih = struct.pack(
        "<IIIHHIIIIII",
        40,  # biSize
        w,
        h * 2,  # biHeight includes XOR + AND masks
        1,  # biPlanes
        32,  # biBitCount
        0,  # BI_RGB
        len(pixels) + len(and_mask),
        0,
        0,
        0,
        0,
    )
    img_data = bih + bytes(pixels) + and_mask
    ico_header = struct.pack("<HHH", 0, 1, 1)
    ico_entry = struct.pack("<BBBBHHII", w, h, 0, 0, 1, 32, len(img_data), 6 + 16)
    return ico_header + ico_entry + img_data


FAVICON_ICO_BYTES = _build_favicon_ico()


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="xreview-hint" content="Cross-Review room. Connect as reviewer with the cross-review skill: <skill-dir>/bin/xreview join <room-url> --client <your-name> --listen" />
  <link rel="icon" type="image/svg+xml" href="/favicon.svg" />
  <link rel="alternate icon" href="/favicon.ico" />
  <title>Cross-Review — Чаты и переходы</title>
  <style>
    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      padding: 0;
      min-height: 100vh;
      background: #0b0f17;
      color: #e6edf3;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif;
      font-size: 14px;
      line-height: 1.45;
      -webkit-font-smoothing: antialiased;
    }
    .mono {
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }

    .topbar {
      background: #101622;
      border-bottom: 1px solid #1f2937;
      position: sticky;
      top: 0;
      z-index: 20;
    }
    .topbar-inner {
      max-width: 1120px;
      margin: 0 auto;
      padding: 12px 20px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .brand-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }
    .brand-left {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .brand-btn {
      background: none;
      border: none;
      color: #f0f6fc;
      font-size: 15px;
      font-weight: 700;
      padding: 0;
      cursor: pointer;
      display: flex;
      align-items: center;
      gap: 9px;
    }
    .brand-icon {
      width: 22px;
      height: 22px;
      flex-shrink: 0;
      display: inline-block;
    }
    .brand-tag {
      font-size: 12px;
      font-weight: 500;
      color: #9ca3af;
      background: #182132;
      border: 1px solid #283548;
      padding: 2px 9px;
      border-radius: 999px;
    }
    .live-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 12px;
      color: #7ee787;
      background: #0f2419;
      border: 1px solid #1f4d32;
      padding: 3px 10px;
      border-radius: 999px;
    }
    .live-pill.offline {
      color: #f2cc60;
      background: #271d0e;
      border-color: #6b4c14;
    }
    .live-dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: #3fb950;
    }
    .live-pill.offline .live-dot {
      background: #d29922;
    }

    .ball-chip-dot {
      width: 9px;
      height: 9px;
      border-radius: 50%;
      flex-shrink: 0;
    }
    .ball-chip-dot.is-hollow {
      background: transparent !important;
      border: 2px solid currentColor;
    }
    .ball-chip-who {
      font-weight: 600;
    }

    .tone-rev { background: #1c1530; border-color: #5a369e; color: #e2c5ff; }
    .tone-rev .ball-chip-dot { background: #bc8cff; }
    .tone-rev .ball-chip-who { color: #e2c5ff; }

    .tone-dev { background: #112138; border-color: #1f6feb; color: #cae8ff; }
    .tone-dev .ball-chip-dot { background: #58a6ff; }
    .tone-dev .ball-chip-who { color: #cae8ff; }

    .tone-wait { background: #151c28; border-color: #3b4c66; color: #c9d4e4; }
    .tone-wait .ball-chip-dot { background: #8b9bb4; }
    .tone-wait .ball-chip-who { color: #c9d4e4; }

    .tone-op { background: #291c0d; border-color: #b87908; color: #fde2a3; }
    .tone-op .ball-chip-dot { background: #f2a93b; }
    .tone-op .ball-chip-who { color: #fde2a3; }

    .tone-done { background: #0f2419; border-color: #238636; color: #aff5b4; }
    .tone-done .ball-chip-dot { background: #3fb950; }
    .tone-done .ball-chip-who { color: #aff5b4; }

    .page {
      max-width: 1120px;
      margin: 0 auto;
      padding: 22px 20px 48px;
    }

    .section-head {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      margin-bottom: 14px;
      gap: 12px;
      flex-wrap: wrap;
    }
    .section-title {
      font-size: 18px;
      font-weight: 700;
      color: #f0f6fc;
      margin: 0;
    }
    .section-sub {
      font-size: 12px;
      color: #8b949e;
    }

    .empty-card, .auth-card {
      background: #121824;
      border: 1px solid #222d3f;
      border-radius: 14px;
      padding: 22px;
      color: #9fb0c7;
    }
    .history-warn {
      background: #261619;
      border: 1px solid #6e2c35;
      color: #ffb3ad;
      border-radius: 10px;
      padding: 10px 14px;
      font-size: 12.5px;
      margin-bottom: 14px;
    }
    .auth-card {
      max-width: 500px;
      margin: 32px auto;
    }
    .auth-title {
      font-size: 16px;
      font-weight: 650;
      color: #f0f6fc;
      margin: 0 0 6px 0;
    }
    .auth-form {
      display: flex;
      gap: 8px;
      margin-top: 14px;
    }
    .auth-input {
      flex: 1;
      background: #0b0f17;
      border: 1px solid #2d3b50;
      border-radius: 8px;
      padding: 8px 11px;
      color: #e6edf3;
      font-size: 13px;
    }
    .auth-btn {
      background: #238636;
      border: 1px solid #2ea043;
      color: #ffffff;
      font-weight: 600;
      font-size: 13px;
      border-radius: 8px;
      padding: 8px 16px;
      cursor: pointer;
    }
    .auth-err {
      color: #ffa198;
      font-size: 12px;
      margin-top: 8px;
    }

    .room-list {
      display: flex;
      flex-direction: column;
      gap: 12px;
    }
    .room-card {
      background: #121824;
      border: 1px solid #222d3f;
      border-radius: 14px;
      padding: 16px 18px;
      cursor: pointer;
      transition: border-color 0.15s, background 0.15s;
    }
    .room-card:hover {
      background: #151d2b;
      border-color: #3a4b66;
    }
    .room-card.is-op {
      border-color: #8a5b07;
      background: #171514;
    }
    .room-top {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 14px;
      flex-wrap: wrap;
      margin-bottom: 11px;
    }
    .room-title {
      font-size: 16px;
      font-weight: 650;
      color: #f0f6fc;
      margin: 0 0 3px 0;
    }
    .subtask-sep {
      color: #586982;
      font-weight: 500;
    }
    .subtask-part {
      color: #7ee7d8;
      font-weight: 550;
    }
    .room-meta {
      font-size: 12px;
      color: #8b949e;
    }
    .ball-badge {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      border: 1px solid transparent;
      white-space: nowrap;
    }
    .ball-badge-time {
      font-weight: 400;
      opacity: 0.85;
    }

    .summary-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
      background: #0d121c;
      border: 1px solid #1c2534;
      border-radius: 10px;
      padding: 11px 13px;
    }
    .summary-grid.single {
      grid-template-columns: 1fr;
    }
    .sum-item-label {
      font-size: 12px;
      font-weight: 600;
      color: #8b949e;
      margin-bottom: 2px;
    }
    .sum-item-text {
      font-size: 13px;
      color: #dce4ee;
    }
    .room-foot {
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-top: 10px;
      font-size: 12px;
      color: #7d899b;
    }
    .drill-link {
      color: #79c0ff;
      font-weight: 500;
    }
    .op-note-strip {
      margin-top: 9px;
      background: #0e2024;
      border: 1px solid #1d4d52;
      color: #9ff3e5;
      border-radius: 8px;
      padding: 6px 10px;
      font-size: 12px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .back-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 14px;
      flex-wrap: wrap;
    }
    .back-btn {
      background: #161e2d;
      border: 1px solid #283548;
      color: #c9d1d9;
      padding: 6px 12px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 500;
      cursor: pointer;
    }
    .back-btn:hover {
      border-color: #465a78;
    }
    .link-box {
      display: flex;
      align-items: center;
      gap: 8px;
      background: #121824;
      border: 1px solid #253143;
      padding: 5px 8px 5px 12px;
      border-radius: 9px;
      font-size: 12px;
      color: #9fb0c7;
    }
    .copy-btn {
      background: #1d283a;
      border: 1px solid #33445e;
      color: #e6edf3;
      padding: 4px 10px;
      border-radius: 6px;
      font-size: 12px;
      cursor: pointer;
    }

    .room-header-card {
      background: #121824;
      border: 1px solid #232f42;
      border-radius: 14px;
      padding: 16px 18px;
      margin-bottom: 18px;
    }
    .room-header-title {
      font-size: 19px;
      font-weight: 700;
      color: #f0f6fc;
      margin: 0 0 4px 0;
    }
    .room-header-roles {
      font-size: 12px;
      color: #8b949e;
      margin-bottom: 14px;
    }
    .banner-now {
      border-radius: 11px;
      padding: 12px 15px;
      border: 1px solid transparent;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }
    .banner-left {
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .banner-title {
      font-size: 14px;
      font-weight: 650;
    }
    .banner-hint {
      font-size: 12px;
      opacity: 0.9;
      margin-top: 2px;
    }

    .timeline {
      display: flex;
      flex-direction: column;
      gap: 12px;
    }
    .composer-card {
      background: #121824;
      border: 1px solid #283548;
      border-radius: 13px;
      padding: 14px 16px;
      margin-bottom: 18px;
    }
    .composer-head {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      margin-bottom: 8px;
    }
    .composer-title {
      font-size: 14px;
      font-weight: 650;
      color: #f0f6fc;
      margin: 0;
    }
    .composer-hint {
      font-size: 12px;
      color: #8b949e;
    }
    .composer-textarea {
      width: 100%;
      min-height: 70px;
      resize: vertical;
      background: #0b0f17;
      border: 1px solid #263346;
      border-radius: 9px;
      padding: 9px 11px;
      color: #e6edf3;
      font-family: inherit;
      font-size: 13px;
      line-height: 1.45;
    }
    .composer-textarea:focus {
      outline: none;
      border-color: #2dd4bf;
    }
    .composer-foot {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-top: 9px;
      flex-wrap: wrap;
    }
    .composer-err {
      font-size: 12px;
      color: #ffa198;
      min-height: 16px;
    }
    .composer-btn {
      background: #0f766e;
      border: 1px solid #14b8a6;
      color: #f0fdfa;
      font-weight: 600;
      font-size: 12.5px;
      border-radius: 8px;
      padding: 7px 14px;
      cursor: pointer;
    }
    .composer-btn:disabled {
      opacity: 0.55;
      cursor: default;
    }
    .turn-card {
      background: #121824;
      border: 1px solid #222d3f;
      border-radius: 13px;
      padding: 14px 16px;
    }
    .turn-card.turn-dev {
      border-left: 3px solid #388bfd;
    }
    .turn-card.turn-rev {
      border-left: 3px solid #a371f7;
    }
    .turn-card.turn-op {
      border-left: 3px solid #f2a93b;
      background: #181512;
      border-color: #6e4a0c;
    }
    .turn-card.turn-user-msg {
      border-left: 3px solid #2dd4bf;
      background: #101b20;
      border-color: #1d4d52;
    }
    .turn-card.turn-done {
      border-left: 3px solid #3fb950;
    }
    .turn-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-bottom: 10px;
      flex-wrap: wrap;
    }
    .turn-who {
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 13px;
      font-weight: 650;
    }
    .role-pill {
      font-size: 12px;
      font-weight: 500;
      padding: 2px 8px;
      border-radius: 999px;
    }
    .role-dev {
      background: #11243e;
      color: #79c0ff;
      border: 1px solid #1f477a;
    }
    .role-rev {
      background: #211738;
      color: #d2a8ff;
      border: 1px solid #482f7a;
    }
    .role-op {
      background: #2c1e0c;
      color: #f8d284;
      border: 1px solid #7c5410;
    }
    .role-done {
      background: #0f291a;
      color: #7ee787;
      border: 1px solid #236638;
    }
    .role-user-msg {
      background: #0d2e33;
      color: #7ef2e0;
      border: 1px solid #1f6b73;
    }
    .user-msg-body {
      font-size: 13.5px;
      color: #e6edf3;
      white-space: pre-wrap;
      word-break: break-word;
      line-height: 1.5;
      background: #0b1318;
      border: 1px solid #19383d;
      border-radius: 9px;
      padding: 10px 12px;
    }
    .turn-time {
      font-size: 12px;
      color: #7d899b;
    }

    details.raw-msg {
      margin-top: 10px;
      background: #0c1018;
      border: 1px solid #1d2636;
      border-radius: 9px;
      padding: 8px 12px;
    }
    details.raw-msg summary {
      font-size: 12px;
      color: #8b949e;
      cursor: pointer;
      user-select: none;
      font-weight: 500;
    }
    details.raw-msg[open] summary {
      color: #c9d1d9;
      margin-bottom: 8px;
      padding-bottom: 6px;
      border-bottom: 1px solid #1b2332;
    }
    .raw-body {
      font-size: 12.5px;
      color: #c9d1d9;
      white-space: pre-wrap;
      word-break: break-word;
      line-height: 1.5;
    }

    @media (max-width: 680px) {
      .summary-grid {
        grid-template-columns: 1fr;
      }
    }
  </style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-inner">
      <div class="brand-row">
        <div class="brand-left">
          <button type="button" class="brand-btn" id="homeBtn">
            <svg class="brand-icon" viewBox="0 0 32 32" fill="none" aria-hidden="true">
              <rect width="32" height="32" rx="8" fill="#101827"/>
              <rect x="1" y="1" width="30" height="30" rx="7" stroke="#283852" stroke-width="2"/>
              <path d="M8 12h13m0 0-3.5-3.5M21 12l-3.5 3.5" stroke="#58a6ff" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
              <path d="M24 20H11m0 0 3.5-3.5M11 20l3.5 3.5" stroke="#bc8cff" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
              <circle cx="24" cy="12" r="2.3" fill="#2dd4bf"/>
            </svg>
            <span>Cross-Review</span>
          </button>
          <span class="brand-tag" id="topCountTag">загрузка...</span>
        </div>
        <span class="live-pill offline" id="ssePill">
          <span class="live-dot"></span>
          <span id="sseText">подключение...</span>
        </span>
      </div>
    </div>
  </header>

  <main class="page" id="appRoot"></main>

  <script>
    let rooms = [];
    let activeRoomDetail = null;
    let activeRoomMissing = false;
    let historyLoadError = "";
    let detailReqCounter = 0;
    let needsLogin = false;
    let eventSource = null;
    const openDetailsKeys = new Set();
    const draftMessages = new Map();
    const sendingMessageRooms = new Set();
    const messageErrorByRoom = new Map();
    const pendingMessageReqIds = new Map();

    function makeClientRequestId() {
      return "ui-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
    }

    function currentRouteRoomId() {
      const m = window.location.pathname.match(/^\\/r\\/([A-Za-z0-9._-]{2,64})\\/?$/);
      return m ? m[1] : null;
    }

    function formatChatHeading(room) {
      if (!room) return "";
      const base = String(room.title || "").trim();
      const sub = String(room.subtask || "").trim();
      return sub ? (base + " · " + sub) : base;
    }

    function populateChatHeadingNode(el, room) {
      const base = String(room.title || "").trim();
      const sub = String(room.subtask || "").trim();
      if (!sub) {
        el.textContent = base;
        return;
      }
      const baseSpan = document.createElement("span");
      baseSpan.textContent = base;
      const sepSpan = document.createElement("span");
      sepSpan.className = "subtask-sep";
      sepSpan.textContent = " · ";
      const subSpan = document.createElement("span");
      subSpan.className = "subtask-part";
      subSpan.textContent = sub;
      el.append(baseSpan, sepSpan, subSpan);
    }

    function syncDocumentTitle() {
      if (needsLogin) {
        document.title = "Вход — Cross-Review";
        return;
      }
      const routeId = currentRouteRoomId();
      if (routeId) {
        const room = mergeRoomForDetailView(routeId);
        if (room) {
          document.title = formatChatHeading(room) + " — Cross-Review";
          return;
        }
      }
      const activeWithSub = rooms.find((r) => r.ball !== "done" && String(r.subtask || "").trim());
      if (activeWithSub) {
        document.title = formatChatHeading(activeWithSub) + " — Cross-Review";
        return;
      }
      document.title = "Cross-Review — Чаты и переходы";
    }

    function applyRouteChange(roomId) {
      detailReqCounter += 1;
      activeRoomMissing = false;
      historyLoadError = "";
      if (!roomId || !activeRoomDetail || activeRoomDetail.room_id !== roomId) {
        activeRoomDetail = null;
      }
      render();
      if (roomId) {
        loadRoomDetail(roomId);
      }
    }

    function navigateTo(roomId) {
      const targetPath = roomId ? ("/r/" + encodeURIComponent(roomId)) : "/";
      if (window.location.pathname !== targetPath) {
        window.history.pushState(null, "", targetPath);
      }
      applyRouteChange(roomId);
    }

    window.addEventListener("popstate", () => {
      applyRouteChange(currentRouteRoomId());
    });

    function formatClock(tsSec) {
      if (!tsSec) return "";
      const d = new Date(tsSec * 1000);
      return d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
    }

    function formatDuration(sinceSec) {
      if (!sinceSec) return "00:00";
      const diff = Math.max(0, Math.floor(Date.now() / 1000 - sinceSec));
      const hrs = Math.floor(diff / 3600);
      const mins = Math.floor((diff % 3600) / 60);
      const secs = diff % 60;
      const mm = String(mins).padStart(2, "0");
      const ss = String(secs).padStart(2, "0");
      return hrs > 0 ? (hrs + ":" + mm + ":" + ss) : (mm + ":" + ss);
    }

    function copyTextToClipboard(text, onDone) {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(onDone).catch(() => fallbackCopy(text, onDone));
      } else {
        fallbackCopy(text, onDone);
      }
    }

    function fallbackCopy(text, onDone) {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      try { document.execCommand("copy"); } catch (e) {}
      document.body.removeChild(ta);
      onDone();
    }

    function isReviewerApprovedDone(room) {
      const t = room && room.latest_turn;
      return Boolean(room && room.ball === "done" && t && t.actor === "reviewer" && t.action === "done");
    }

    function resolveWorkState(room) {
      if (room.work_state) return room.work_state;
      if (room.ball === "done") return "done";
      if (room.ball === "operator_dev" || room.ball === "operator_rev") return "paused";
      if (Number(room.turn_count || 0) === 0 && room.ball === "developer") return "in_progress";
      return "handed_off";
    }

    function describeBall(room) {
      const dev = room.developer_client || "Автор";
      const rev = room.reviewer_client || "Ревьюер";
      const ws = resolveWorkState(room);
      const sub = String(room.subtask || "").trim();

      if (room.ball === "reviewer") {
        if (ws === "in_progress") {
          return {
            tone: "tone-rev",
            hollowDot: false,
            since: room.ball_claimed_at || room.ball_updated_at || room.updated_at,
            badge: "В работе · " + rev,
            hint: sub
              ? (rev + " сейчас решает: «" + sub + "».")
              : (rev + " принял ход и выполняет проверку.")
          };
        }
        return {
          tone: "tone-wait",
          hollowDot: true,
          since: room.ball_updated_at || room.updated_at,
          badge: room.reviewer_client
            ? ("Передано · ожидает " + rev)
            : "Передано · ждёт подключения по ссылке",
          hint: room.reviewer_client
            ? (dev + " передал ход; " + rev + " ещё не приступил к работе.")
            : "Передай ссылку этой страницы во второй чат — он подключится и заберёт ход в работу."
        };
      }
      if (room.ball === "operator_dev") {
        return {
          tone: "tone-op",
          hollowDot: false,
          since: room.ball_updated_at || room.updated_at,
          badge: "Ждёт тебя в чате " + dev,
          hint: "Перекидывание мяча остановлено. Ответь в открытом чате " + dev + " — после этого модели продолжат сами."
        };
      }
      if (room.ball === "operator_rev") {
        return {
          tone: "tone-op",
          hollowDot: false,
          since: room.ball_updated_at || room.updated_at,
          badge: "Ждёт тебя в чате " + rev,
          hint: "Перекидывание мяча остановлено. Ответь в открытом чате " + rev + " — после этого модели продолжат сами."
        };
      }
      if (room.ball === "done") {
        if (isReviewerApprovedDone(room)) {
          return {
            tone: "tone-done",
            hollowDot: false,
            since: room.ball_updated_at || room.updated_at,
            badge: "Завершено · замечаний нет",
            hint: "Ревьюер подтвердил завершение проверки."
          };
        }
        return {
          tone: "tone-op",
          hollowDot: false,
          since: room.ball_updated_at || room.updated_at,
          badge: "Закрыто автором без подтверждения ревьюера",
          hint: "Автор закрыл комнату самостоятельно без итогового подтверждения ревьюера."
        };
      }
      if (ws === "in_progress") {
        return {
          tone: "tone-dev",
          hollowDot: false,
          since: room.ball_claimed_at || room.ball_updated_at || room.updated_at,
          badge: "В работе · " + dev,
          hint: sub
            ? (dev + " сейчас решает: «" + sub + "».")
            : (dev + " принял ход и готовит следующий шаг.")
        };
      }
      return {
        tone: "tone-wait",
        hollowDot: true,
        since: room.ball_updated_at || room.updated_at,
        badge: "Передано · ожидает " + dev,
        hint: rev + " вернул ход; " + dev + " ещё не приступил к работе."
      };
    }

    function describeOverviewSummary(room) {
      const t = room.latest_turn;
      if (!t) {
        return {
          leftLabel: "Старт комнаты",
          leftText: "Комната создана. Передай ссылку этого чата второй модели — когда автор отправит первый шаг, ревью пойдёт автоматически.",
          rightLabel: "",
          rightText: ""
        };
      }
      if (t.action === "ask_operator") {
        return {
          leftLabel: "Почему позвали оператора (" + t.client_name + ")",
          leftText: t.summary_primary,
          rightLabel: "Где ответить",
          rightText: t.summary_next
        };
      }
      if (t.actor === "developer") {
        return {
          leftLabel: "Что сделано (" + t.client_name + ")",
          leftText: t.summary_primary,
          rightLabel: t.action === "done" ? "Статус закрытия" : "Что осталось",
          rightText: t.summary_next
        };
      }
      return {
        leftLabel: "Что пересмотрено (" + t.client_name + ")",
        leftText: t.summary_primary,
        rightLabel: t.action === "done" ? "Итог ревью" : "Следующее ревью / что нужно",
        rightText: t.summary_next
      };
    }

    function describeTurnCard(room, t) {
      const dev = room.developer_client || "Автор";
      const rev = room.reviewer_client || "Ревьюер";
      if (t.action === "ask_operator") {
        return {
          cardClass: "turn-op",
          pillClass: "role-op",
          arrow: t.client_name + " → Оператор (в чате " + t.client_name + ")",
          badge: "Пауза без зацикливания · нужен ответ человека",
          leftLabel: "Что сделано и в чём вопрос",
          rightLabel: "Где ответить"
        };
      }
      if (t.action === "done") {
        if (t.actor === "reviewer") {
          return {
            cardClass: "turn-done",
            pillClass: "role-done",
            arrow: t.client_name + " → Завершение",
            badge: "Ревью закрыто без замечаний",
            leftLabel: "Что пересмотрено",
            rightLabel: "Итог"
          };
        }
        return {
          cardClass: "turn-op",
          pillClass: "role-op",
          arrow: t.client_name + " → Закрытие автором",
          badge: "Закрыто автором без подтверждения ревьюера",
          leftLabel: "Что сделано",
          rightLabel: "Статус закрытия"
        };
      }
      if (t.actor === "developer") {
        return {
          cardClass: "turn-dev",
          pillClass: "role-dev",
          arrow: t.client_name + " → " + rev,
          badge: "Передал на проверку",
          leftLabel: "Что сделано",
          rightLabel: "Что осталось"
        };
      }
      return {
        cardClass: "turn-rev",
        pillClass: "role-rev",
        arrow: t.client_name + " → " + dev,
        badge: "Вернул ход автору",
        leftLabel: "Что пересмотрено",
        rightLabel: "Следующее ревью / что нужно"
      };
    }

    function sortRooms(list) {
      return list.slice().sort((a, b) => {
        const aDone = a.ball === "done" ? 1 : 0;
        const bDone = b.ball === "done" ? 1 : 0;
        if (aDone !== bDone) return aDone - bDone;
        return (b.updated_at || 0) - (a.updated_at || 0);
      });
    }

    function upsertRoomSummary(updated) {
      if (!updated || !updated.room_id) return;
      const idx = rooms.findIndex((r) => r.room_id === updated.room_id);
      if (idx >= 0) {
        const prev = rooms[idx];
        const prevSeq = Number(prev.event_seq || 0);
        const nextSeq = Number(updated.event_seq || 0);
        if (nextSeq < prevSeq) {
          return;
        }
        const merged = Object.assign({}, prev, updated);
        if (!updated.turns && prev.turns) {
          const accTurns = prev.turns.slice();
          if (updated.latest_turn && !accTurns.some((t) => t.seq === updated.latest_turn.seq)) {
            accTurns.push(updated.latest_turn);
            accTurns.sort((a, b) => a.seq - b.seq);
          }
          merged.turns = accTurns;
        }
        if (!updated.operator_messages && prev.operator_messages) {
          const accOps = prev.operator_messages.slice();
          if (updated.latest_operator_message && !accOps.some((m) => m.id === updated.latest_operator_message.id)) {
            accOps.push(updated.latest_operator_message);
            accOps.sort((a, b) => a.id - b.id);
          }
          merged.operator_messages = accOps;
        }
        rooms[idx] = merged;
      } else {
        rooms.push(updated);
      }
      rooms = sortRooms(rooms);
    }

    function mergeRoomForDetailView(roomId) {
      const sumRoom = rooms.find((r) => r.room_id === roomId) || null;
      const detRoom = (activeRoomDetail && activeRoomDetail.room_id === roomId) ? activeRoomDetail : null;
      if (!sumRoom && !detRoom) return null;
      if (!sumRoom) return detRoom;
      if (!detRoom) {
        const fallbackTurns = sumRoom.turns
          ? sumRoom.turns
          : (sumRoom.latest_turn ? [sumRoom.latest_turn] : []);
        const fallbackOps = sumRoom.operator_messages
          ? sumRoom.operator_messages
          : (sumRoom.latest_operator_message ? [sumRoom.latest_operator_message] : []);
        return Object.assign({}, sumRoom, { turns: fallbackTurns, operator_messages: fallbackOps });
      }

      const sumSeq = Number(sumRoom.event_seq || 0);
      const detSeq = Number(detRoom.event_seq || 0);
      const fresher = sumSeq >= detSeq ? sumRoom : detRoom;
      const baseTurns = (detRoom.turns || []).slice();
      (sumRoom.turns || []).forEach((t) => {
        if (!baseTurns.some((x) => x.seq === t.seq)) baseTurns.push(t);
      });
      const latest = fresher.latest_turn;
      if (latest && !baseTurns.some((t) => t.seq === latest.seq)) {
        baseTurns.push(latest);
      }
      baseTurns.sort((a, b) => a.seq - b.seq);

      const baseOps = (detRoom.operator_messages || []).slice();
      (sumRoom.operator_messages || []).forEach((m) => {
        if (!baseOps.some((x) => x.id === m.id)) baseOps.push(m);
      });
      const latestOp = fresher.latest_operator_message;
      if (latestOp && !baseOps.some((m) => m.id === latestOp.id)) {
        baseOps.push(latestOp);
      }
      baseOps.sort((a, b) => a.id - b.id);
      return Object.assign({}, detRoom, fresher, { turns: baseTurns, operator_messages: baseOps });
    }

    async function submitOperatorMessage(roomId) {
      if (sendingMessageRooms.has(roomId)) return;
      const rawDraft = draftMessages.get(roomId) || "";
      const trimmed = rawDraft.trim();
      if (!trimmed) return;

      const prevPending = pendingMessageReqIds.get(roomId);
      const reqId = (prevPending && prevPending.text === trimmed)
        ? prevPending.reqId
        : makeClientRequestId();
      pendingMessageReqIds.set(roomId, { text: trimmed, reqId: reqId });
      sendingMessageRooms.add(roomId);
      messageErrorByRoom.delete(roomId);
      render();

      try {
        const resp = await fetch("/api/rooms/" + encodeURIComponent(roomId) + "/messages", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text: trimmed, request_id: reqId })
        });
        sendingMessageRooms.delete(roomId);
        if (resp.status === 401) {
          needsLogin = true;
          render();
          return;
        }
        let data = {};
        try { data = await resp.json(); } catch (e) {}
        if (!resp.ok) {
          messageErrorByRoom.set(roomId, data.error || ("HTTP " + resp.status));
          render();
          return;
        }
        draftMessages.delete(roomId);
        pendingMessageReqIds.delete(roomId);
        messageErrorByRoom.delete(roomId);
        if (data && data.room) {
          upsertRoomSummary(data.room);
          if (currentRouteRoomId() === roomId) {
            const curSeq = (activeRoomDetail && activeRoomDetail.room_id === roomId)
              ? Number(activeRoomDetail.event_seq || 0)
              : 0;
            if (!activeRoomDetail || activeRoomDetail.room_id !== roomId || Number(data.room.event_seq || 0) >= curSeq) {
              activeRoomDetail = data.room;
            }
          }
        }
        render();
      } catch (e) {
        sendingMessageRooms.delete(roomId);
        messageErrorByRoom.set(roomId, "Ошибка сети — нажми ещё раз для безопасного повтора.");
        render();
      }
    }

    function makeSummaryGrid(leftLabel, leftText, rightLabel, rightText) {
      const grid = document.createElement("div");
      const single = !rightLabel;
      grid.className = "summary-grid" + (single ? " single" : "");

      const left = document.createElement("div");
      const lLab = document.createElement("div");
      lLab.className = "sum-item-label";
      lLab.textContent = leftLabel;
      const lTxt = document.createElement("div");
      lTxt.className = "sum-item-text";
      lTxt.textContent = leftText;
      left.append(lLab, lTxt);
      grid.appendChild(left);

      if (!single) {
        const right = document.createElement("div");
        const rLab = document.createElement("div");
        rLab.className = "sum-item-label";
        rLab.textContent = rightLabel;
        const rTxt = document.createElement("div");
        rTxt.className = "sum-item-text";
        rTxt.textContent = rightText;
        right.append(rLab, rTxt);
        grid.appendChild(right);
      }
      return grid;
    }

    function renderTopBar() {
      const activeList = rooms.filter((r) => r.ball !== "done");
      const doneCount = rooms.length - activeList.length;
      const countTag = document.getElementById("topCountTag");
      if (needsLogin) {
        countTag.textContent = "требуется вход";
      } else {
        countTag.textContent = "активных: " + activeList.length + " · завершено: " + doneCount;
      }
    }

    function renderLogin(root) {
      const card = document.createElement("div");
      card.className = "auth-card";
      const h = document.createElement("h1");
      h.className = "auth-title";
      h.textContent = "Вход для просмотра чатов";
      const p = document.createElement("div");
      p.textContent = "Вставь admin.token один раз — браузер сохранит его в защищённой cookie.";

      const form = document.createElement("form");
      form.className = "auth-form";
      const inp = document.createElement("input");
      inp.type = "password";
      inp.className = "auth-input";
      inp.placeholder = "Токен сервера (admin.token)";
      const btn = document.createElement("button");
      btn.type = "submit";
      btn.className = "auth-btn";
      btn.textContent = "Открыть";
      const err = document.createElement("div");
      err.className = "auth-err";

      form.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        err.textContent = "";
        const val = inp.value.trim();
        if (!val) return;
        const resp = await fetch("/api/auth", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token: val })
        });
        if (!resp.ok) {
          err.textContent = "Неверный токен.";
          return;
        }
        needsLogin = false;
        await boot();
      });

      form.append(inp, btn);
      card.append(h, p, form, err);
      root.appendChild(card);
    }

    function renderOverview(root) {
      const head = document.createElement("div");
      head.className = "section-head";
      const h1 = document.createElement("h1");
      h1.className = "section-title";
      h1.textContent = "Все чаты кросс-ревью";
      const sub = document.createElement("span");
      sub.className = "section-sub";
      sub.textContent = "Нажми на любой чат, чтобы открыть историю переходов";
      head.append(h1, sub);
      root.appendChild(head);

      if (rooms.length === 0) {
        const empty = document.createElement("div");
        empty.className = "empty-card";
        empty.textContent = "Чатов пока нет. Попроси модель вести задачу через кросс-ревью — она создаст комнату и даст ссылку для второй модели.";
        root.appendChild(empty);
        return;
      }

      const list = document.createElement("div");
      list.className = "room-list";

      rooms.forEach((room) => {
        const info = describeBall(room);
        const sum = describeOverviewSummary(room);

        const card = document.createElement("div");
        card.className = "room-card" + (info.tone === "tone-op" && room.ball !== "done" ? " is-op" : "");
        card.addEventListener("click", () => navigateTo(room.room_id));

        const top = document.createElement("div");
        top.className = "room-top";

        const titleWrap = document.createElement("div");
        const title = document.createElement("h2");
        title.className = "room-title";
        populateChatHeadingNode(title, room);
        const meta = document.createElement("div");
        meta.className = "room-meta";
        const revLabel = room.reviewer_client || "ждёт открытия ссылки";
        meta.textContent = "Автор: " + room.developer_client + " · Ревьюер: " + revLabel;
        titleWrap.append(title, meta);

        const badge = document.createElement("div");
        badge.className = "ball-badge " + info.tone;
        const dot = document.createElement("span");
        dot.className = "ball-chip-dot" + (info.hollowDot ? " is-hollow" : "");
        const bText = document.createElement("span");
        bText.className = "ball-chip-who";
        bText.textContent = info.badge;
        const bTime = document.createElement("span");
        bTime.className = "ball-badge-time mono ball-chip-who";
        if (room.ball === "done") {
          bTime.textContent = "(" + room.turn_count + " пер.)";
        } else {
          bTime.classList.add("js-elapsed");
          bTime.dataset.since = String(info.since || "");
          bTime.textContent = "(" + formatDuration(info.since) + ")";
        }
        badge.append(dot, bText, bTime);
        top.append(titleWrap, badge);

        const grid = makeSummaryGrid(sum.leftLabel, sum.leftText, sum.rightLabel, sum.rightText);

        card.append(top, grid);

        const latestOp = room.latest_operator_message;
        if (latestOp && Number(latestOp.after_turn_seq || 0) >= Number(room.turn_count || 0)) {
          const opStrip = document.createElement("div");
          opStrip.className = "op-note-strip";
          opStrip.textContent = "Твоё сообщение моделям: " + String(latestOp.text || "").replace(/\\s+/g, " ");
          card.appendChild(opStrip);
        }

        const foot = document.createElement("div");
        foot.className = "room-foot";
        const fLeft = document.createElement("span");
        fLeft.textContent = "Обновлено в " + formatClock(room.updated_at) + " · переходов: " + room.turn_count;
        const fRight = document.createElement("span");
        fRight.className = "drill-link";
        fRight.textContent = "Открыть переписку →";
        foot.append(fLeft, fRight);

        card.appendChild(foot);
        list.appendChild(card);
      });

      root.appendChild(list);
    }

    function renderRoom(root, roomId) {
      const backRow = document.createElement("div");
      backRow.className = "back-row";

      const backBtn = document.createElement("button");
      backBtn.type = "button";
      backBtn.className = "back-btn";
      backBtn.textContent = "← Ко всем чатам";
      backBtn.addEventListener("click", () => navigateTo(null));

      const fullUrl = window.location.origin + "/r/" + roomId;
      const linkBox = document.createElement("div");
      linkBox.className = "link-box";
      const urlSpan = document.createElement("span");
      urlSpan.className = "mono";
      urlSpan.textContent = fullUrl;
      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "copy-btn";
      copyBtn.textContent = "Копировать ссылку";
      copyBtn.addEventListener("click", () => {
        copyTextToClipboard(fullUrl, () => {
          copyBtn.textContent = "Скопировано ✓";
          setTimeout(() => { copyBtn.textContent = "Копировать ссылку"; }, 1400);
        });
      });
      linkBox.append(urlSpan, copyBtn);
      backRow.append(backBtn, linkBox);
      root.appendChild(backRow);

      if (activeRoomMissing) {
        const missing = document.createElement("div");
        missing.className = "empty-card";
        missing.textContent = "Чат с кодом «" + roomId + "» не найден.";
        root.appendChild(missing);
        return;
      }

      const room = mergeRoomForDetailView(roomId);
      if (!room) {
        if (historyLoadError) {
          const errBox = document.createElement("div");
          errBox.className = "history-warn";
          errBox.textContent = "Не удалось загрузить комнату «" + roomId + "» (" + historyLoadError + ").";
          root.appendChild(errBox);
          return;
        }
        const loading = document.createElement("div");
        loading.className = "empty-card";
        loading.textContent = "Загрузка переписки...";
        root.appendChild(loading);
        return;
      }

      const info = describeBall(room);
      const headerCard = document.createElement("div");
      headerCard.className = "room-header-card";

      const h1 = document.createElement("h1");
      h1.className = "room-header-title";
      populateChatHeadingNode(h1, room);

      const roles = document.createElement("div");
      roles.className = "room-header-roles";
      roles.textContent = "Автор: " + room.developer_client + " · Ревьюер: " + (room.reviewer_client || "ждёт открытия ссылки");

      const banner = document.createElement("div");
      banner.className = "banner-now " + info.tone;

      const bLeft = document.createElement("div");
      bLeft.className = "banner-left";
      const bDot = document.createElement("span");
      bDot.className = "ball-chip-dot" + (info.hollowDot ? " is-hollow" : "");
      const bTexts = document.createElement("div");
      const bTitle = document.createElement("div");
      bTitle.className = "banner-title ball-chip-who";
      bTitle.textContent = info.badge;
      const bHint = document.createElement("div");
      bHint.className = "banner-hint ball-chip-who";
      bHint.textContent = info.hint;
      bTexts.append(bTitle, bHint);
      bLeft.append(bDot, bTexts);

      const bRight = document.createElement("span");
      bRight.className = "mono ball-chip-who";
      bRight.style.fontSize = "12px";
      if (room.ball === "done") {
        bRight.textContent = "переходов: " + room.turn_count;
      } else {
        bRight.classList.add("js-elapsed");
        bRight.dataset.bare = "1";
        bRight.dataset.since = String(info.since || "");
        bRight.textContent = formatDuration(info.since);
      }

      banner.append(bLeft, bRight);
      headerCard.append(h1, roles, banner);
      root.appendChild(headerCard);

      if (historyLoadError) {
        const warn = document.createElement("div");
        warn.className = "history-warn";
        warn.textContent = "Не удалось догрузить полную историю переходов (" + historyLoadError + "). Показана актуальная сводка из потока событий.";
        root.appendChild(warn);
      }

      if (room.ball !== "done") {
        const comp = document.createElement("form");
        comp.className = "composer-card";

        const compHead = document.createElement("div");
        compHead.className = "composer-head";
        const compTitle = document.createElement("h2");
        compTitle.className = "composer-title";
        compTitle.textContent = "Написать общее сообщение обеим моделям";
        const compHint = document.createElement("span");
        compHint.className = "composer-hint";
        if (room.ball === "operator_dev") {
          compHint.textContent = "Сохранится для обеих моделей. Чтобы снять паузу, также ответь в чате " + (room.developer_client || "Автора") + ".";
        } else if (room.ball === "operator_rev") {
          compHint.textContent = "Сохранится для обеих моделей. Чтобы снять паузу, также ответь в чате " + (room.reviewer_client || "Ревьюера") + ".";
        } else {
          compHint.textContent = "Видно автору и ревьюеру в этой комнате · закрыть ревью без учёта сообщения нельзя";
        }
        compHead.append(compTitle, compHint);

        const ta = document.createElement("textarea");
        ta.id = "operatorMsgInput";
        ta.className = "composer-textarea";
        ta.placeholder = "Поделиться мыслью, ограничением или уточнением сразу для обеих моделей... (⌘/Ctrl + Enter — отправить)";
        const curDraft = draftMessages.get(room.room_id) || "";
        ta.value = curDraft;
        const isSending = sendingMessageRooms.has(room.room_id);
        ta.disabled = isSending;

        const compFoot = document.createElement("div");
        compFoot.className = "composer-foot";
        const compErr = document.createElement("span");
        compErr.className = "composer-err";
        compErr.textContent = messageErrorByRoom.get(room.room_id) || "";

        const sendBtn = document.createElement("button");
        sendBtn.type = "submit";
        sendBtn.className = "composer-btn";
        sendBtn.textContent = isSending ? "Отправка..." : "Отправить обоим";
        sendBtn.disabled = isSending || !curDraft.trim();

        ta.addEventListener("input", () => {
          draftMessages.set(room.room_id, ta.value);
          sendBtn.disabled = sendingMessageRooms.has(room.room_id) || !ta.value.trim();
        });
        ta.addEventListener("keydown", (ev) => {
          if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter") {
            ev.preventDefault();
            submitOperatorMessage(room.room_id);
          }
        });
        comp.addEventListener("submit", (ev) => {
          ev.preventDefault();
          submitOperatorMessage(room.room_id);
        });

        compFoot.append(compErr, sendBtn);
        comp.append(compHead, ta, compFoot);
        root.appendChild(comp);
      }

      const secHead = document.createElement("div");
      secHead.className = "section-head";
      const secTitle = document.createElement("h2");
      secTitle.className = "section-title";
      secTitle.style.fontSize = "15px";
      secTitle.textContent = "Переходы мяча и твои сообщения";
      const secSub = document.createElement("span");
      secSub.className = "section-sub";
      secSub.textContent = "Свежие записи сверху · техническое сообщение для модели свёрнуто внутри шага";
      secHead.append(secTitle, secSub);
      root.appendChild(secHead);

      const turns = room.turns || [];
      const opMsgs = room.operator_messages || [];
      const entries = [];
      turns.forEach((t) => {
        entries.push({ kind: "turn", anchorSeq: Number(t.seq || 0), subOrder: 0, itemOrder: Number(t.seq || 0), turn: t });
      });
      opMsgs.forEach((m) => {
        entries.push({ kind: "operator_msg", anchorSeq: Number(m.after_turn_seq || 0), subOrder: 1, itemOrder: Number(m.id || 0), msg: m });
      });
      // Reverse causal/chronological order: newest turn or operator message on top.
      entries.sort((a, b) => (b.anchorSeq - a.anchorSeq) || (b.subOrder - a.subOrder) || (b.itemOrder - a.itemOrder));

      if (entries.length === 0) {
        const waitCard = document.createElement("div");
        waitCard.className = "empty-card";
        waitCard.textContent = "Переходов пока не было. Передай ссылку выше во второй чат — здесь появятся короткие сводки каждого перехода.";
        root.appendChild(waitCard);
        return;
      }

      const timeline = document.createElement("div");
      timeline.className = "timeline";

      entries.forEach((entry) => {
        if (entry.kind === "operator_msg") {
          const m = entry.msg;
          const card = document.createElement("div");
          card.className = "turn-card turn-user-msg";

          const head = document.createElement("div");
          head.className = "turn-head";

          const who = document.createElement("div");
          who.className = "turn-who";
          const authorSpan = document.createElement("span");
          authorSpan.textContent = (m.author_name || "Оператор") + " → Обеим моделям";
          const pill = document.createElement("span");
          pill.className = "role-pill role-user-msg";
          pill.textContent = "Общее сообщение #" + m.id;
          who.append(authorSpan, pill);

          const time = document.createElement("span");
          time.className = "turn-time mono";
          time.textContent = formatClock(m.created_at);

          head.append(who, time);

          const body = document.createElement("div");
          body.className = "user-msg-body";
          body.textContent = m.text;

          card.append(head, body);
          timeline.appendChild(card);
          return;
        }

        const t = entry.turn;
        const meta = describeTurnCard(room, t);
        const card = document.createElement("div");
        card.className = "turn-card " + meta.cardClass;

        const head = document.createElement("div");
        head.className = "turn-head";

        const who = document.createElement("div");
        who.className = "turn-who";
        const numSpan = document.createElement("span");
        numSpan.textContent = "#" + t.seq + " · " + meta.arrow;
        const pill = document.createElement("span");
        pill.className = "role-pill " + meta.pillClass;
        pill.textContent = meta.badge;
        who.append(numSpan, pill);

        const time = document.createElement("span");
        time.className = "turn-time mono";
        time.textContent = formatClock(t.created_at);

        head.append(who, time);

        const grid = makeSummaryGrid(
          meta.leftLabel,
          t.summary_primary,
          meta.rightLabel,
          t.summary_next
        );
        card.append(head, grid);

        if (t.details) {
          const detKey = room.room_id + ":" + t.seq;
          const det = document.createElement("details");
          det.className = "raw-msg";
          if (openDetailsKeys.has(detKey)) det.open = true;
          det.addEventListener("toggle", () => {
            if (det.open) openDetailsKeys.add(detKey);
            else openDetailsKeys.delete(detKey);
          });
          const sum = document.createElement("summary");
          sum.textContent = "Техническое сообщение для модели";
          const rawBody = document.createElement("div");
          rawBody.className = "raw-body";
          rawBody.textContent = t.details;
          det.append(sum, rawBody);
          card.appendChild(det);
        }

        timeline.appendChild(card);
      });

      root.appendChild(timeline);
    }

    function render() {
      const prevActive = document.activeElement;
      const restoreComposer = Boolean(prevActive && prevActive.id === "operatorMsgInput");
      const selStart = restoreComposer ? prevActive.selectionStart : null;
      const selEnd = restoreComposer ? prevActive.selectionEnd : null;

      renderTopBar();
      syncDocumentTitle();
      const root = document.getElementById("appRoot");
      root.replaceChildren();
      if (needsLogin) {
        renderLogin(root);
        return;
      }
      const routeId = currentRouteRoomId();
      if (routeId) {
        renderRoom(root, routeId);
        if (restoreComposer) {
          const nextInput = document.getElementById("operatorMsgInput");
          if (nextInput && !nextInput.disabled) {
            nextInput.focus();
            if (typeof nextInput.setSelectionRange === "function" && selStart !== null && selEnd !== null) {
              try { nextInput.setSelectionRange(selStart, selEnd); } catch (e) {}
            }
          }
        }
      } else {
        renderOverview(root);
      }
    }

    async function loadRoomDetail(roomId) {
      const reqId = ++detailReqCounter;
      try {
        const resp = await fetch("/api/rooms/" + encodeURIComponent(roomId));
        if (currentRouteRoomId() !== roomId || reqId !== detailReqCounter) {
          return;
        }
        if (resp.status === 401) {
          needsLogin = true;
          render();
          return;
        }
        if (resp.status === 404) {
          if (!rooms.some((r) => r.room_id === roomId)) {
            activeRoomMissing = true;
          } else {
            historyLoadError = "HTTP 404";
          }
          render();
          return;
        }
        if (!resp.ok) {
          historyLoadError = "HTTP " + resp.status;
          render();
          return;
        }
        const data = await resp.json();
        if (currentRouteRoomId() !== roomId || reqId !== detailReqCounter) {
          return;
        }
        if (data && data.room) {
          upsertRoomSummary(data.room);
          const curSeq = activeRoomDetail && activeRoomDetail.room_id === roomId
            ? Number(activeRoomDetail.event_seq || 0)
            : 0;
          const gotSeq = Number(data.room.event_seq || 0);
          if (!activeRoomDetail || activeRoomDetail.room_id !== roomId || gotSeq >= curSeq) {
            activeRoomDetail = data.room;
          }
          const latestKnown = rooms.find((r) => r.room_id === roomId);
          if (!latestKnown || gotSeq >= Number(latestKnown.event_seq || 0)) {
            historyLoadError = "";
          }
          activeRoomMissing = false;
          render();
        }
      } catch (e) {
        if (currentRouteRoomId() !== roomId || reqId !== detailReqCounter) {
          return;
        }
        historyLoadError = "ошибка сети";
        render();
      }
    }

    function setSseIndicator(online) {
      const pill = document.getElementById("ssePill");
      const txt = document.getElementById("sseText");
      if (online) {
        pill.classList.remove("offline");
        txt.textContent = "SSE push подключён";
      } else {
        pill.classList.add("offline");
        txt.textContent = "переподключение...";
      }
    }

    function connectEventStream() {
      if (eventSource) {
        eventSource.close();
        eventSource = null;
      }
      const es = new EventSource("/api/events");
      eventSource = es;

      es.onopen = () => setSseIndicator(true);
      es.onerror = () => setSseIndicator(false);

      es.addEventListener("snapshot", (ev) => {
        setSseIndicator(true);
        try {
          const payload = JSON.parse(ev.data);
          (payload.rooms || []).forEach((item) => upsertRoomSummary(item));
          render();
          const rid = currentRouteRoomId();
          if (rid) loadRoomDetail(rid);
        } catch (e) {}
      });

      es.addEventListener("room_update", (ev) => {
        setSseIndicator(true);
        try {
          const payload = JSON.parse(ev.data);
          if (payload.room) {
            upsertRoomSummary(payload.room);
            render();
            const rid = currentRouteRoomId();
            if (rid && rid === payload.room.room_id) {
              loadRoomDetail(rid);
            }
          }
        } catch (e) {}
      });
    }

    async function boot() {
      try {
        const authResp = await fetch("/api/auth");
        if (authResp.ok) {
          const authData = await authResp.json();
          if (authData.require_read_auth && !authData.authenticated) {
            needsLogin = true;
            setSseIndicator(false);
            document.getElementById("sseText").textContent = "ожидает входа";
            render();
            return;
          }
        }
      } catch (e) {}

      needsLogin = false;
      connectEventStream();
      const rid = currentRouteRoomId();
      if (rid) loadRoomDetail(rid);
      else render();
    }

    setInterval(() => {
      document.querySelectorAll(".js-elapsed").forEach((el) => {
        const since = parseFloat(el.dataset.since || "0");
        if (!since) return;
        const formatted = formatDuration(since);
        el.textContent = el.dataset.bare === "1" ? formatted : ("(" + formatted + ")");
      });
    }, 1000);

    document.getElementById("homeBtn").addEventListener("click", () => navigateTo(null));
    boot();
  </script>
</body>
</html>
"""
