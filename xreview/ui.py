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
      width: 100%;
      padding: 10px clamp(16px, 2.4vw, 36px);
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .brand-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 14px;
      flex-wrap: wrap;
    }
    .brand-left {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
      min-width: 0;
    }
    .brand-right {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
      min-width: 0;
    }
    .top-room-roles {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
      min-width: 0;
    }
    .role-badge-pair {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 3px 10px;
      border-radius: 999px;
      font-size: 12px;
      border: 1px solid #283548;
      background: #141c2b;
      max-width: 100%;
      min-width: 0;
    }
    .role-badge-val {
      font-weight: 650;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .role-badge-pair.is-author {
      background: #102038;
      border-color: #1f477a;
      color: #cae8ff;
    }
    .role-badge-pair.is-reviewer {
      background: #1c1530;
      border-color: #482f7a;
      color: #e2c5ff;
    }
    .role-badge-pair.is-active-holder {
      box-shadow: 0 0 0 1.5px currentColor;
    }
    .role-badge-key {
      opacity: 0.78;
      font-weight: 500;
      flex-shrink: 0;
    }
    .top-screen-nav {
      display: inline-flex;
      align-items: center;
      background: #0b1019;
      border: 1px solid #243145;
      border-radius: 9px;
      padding: 2px;
      gap: 2px;
    }
    .top-screen-btn {
      background: transparent;
      border: none;
      color: #93a3b8;
      font-size: 12.5px;
      font-weight: 650;
      padding: 5px 12px;
      border-radius: 7px;
      cursor: pointer;
      white-space: nowrap;
    }
    .top-screen-btn:hover {
      color: #e6edf3;
    }
    .top-screen-btn.active {
      background: #1b283d;
      color: #f0f6fc;
    }
    .screen-switcher {
      display: inline-flex;
      align-items: center;
      background: #101622;
      border: 1px solid #253347;
      border-radius: 11px;
      padding: 4px;
      gap: 4px;
      margin-bottom: 16px;
      flex-wrap: wrap;
    }
    .screen-switch-btn {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      background: transparent;
      border: 1px solid transparent;
      color: #94a3b8;
      font-size: 13.5px;
      font-weight: 700;
      padding: 7px 15px;
      border-radius: 8px;
      cursor: pointer;
    }
    .screen-switch-btn:hover {
      color: #f0f6fc;
    }
    .screen-switch-btn.active {
      background: #1b283d;
      border-color: #388bfd;
      color: #f0f6fc;
    }
    .screen-switch-count {
      font-size: 11.5px;
      font-weight: 650;
      padding: 1px 7px;
      border-radius: 999px;
      background: #0d131f;
      border: 1px solid #263449;
      color: #9fb0c7;
    }
    .screen-switch-btn.active .screen-switch-count {
      background: #11223b;
      border-color: #2f5685;
      color: #cae8ff;
    }
    .filter-tabs {
      display: inline-flex;
      align-items: center;
      flex-wrap: wrap;
      background: #111723;
      border: 1px solid #253246;
      border-radius: 9px;
      padding: 2px;
      gap: 2px;
    }
    .filter-tab {
      background: transparent;
      border: none;
      color: #93a1b5;
      font-size: 12px;
      font-weight: 600;
      padding: 5px 11px;
      border-radius: 7px;
      cursor: pointer;
    }
    .filter-tab:hover {
      color: #e6edf3;
    }
    .filter-tab.active {
      background: #1e2a3d;
      color: #f0f6fc;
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

    .tone-paused { background: #221c12; border-color: #8b6a1e; color: #f6dc9f; }
    .tone-paused .ball-chip-dot { background: #e3b341; }
    .tone-paused .ball-chip-who { color: #f6dc9f; }

    .page {
      width: 100%;
      padding: 20px clamp(16px, 2.4vw, 36px) 52px;
    }

    .section-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 14px;
      gap: 12px;
      flex-wrap: wrap;
    }
    .section-head-right {
      display: inline-flex;
      align-items: center;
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
    .overview-stats {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .stat-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 550;
      background: #131b29;
      border: 1px solid #243247;
      color: #b7c5d8;
      max-width: 100%;
    }
    .stat-pill.is-alert {
      background: #291c0d;
      border-color: #b87908;
      color: #fde2a3;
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
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto;
      align-items: start;
      gap: 16px;
      margin-bottom: 12px;
    }
    .room-title-wrap {
      min-width: 0;
    }
    .room-title {
      font-size: 16px;
      font-weight: 650;
      color: #f0f6fc;
      margin: 0 0 6px 0;
      line-height: 1.38;
      word-break: break-word;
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
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 12px;
      color: #8b949e;
    }
    .ball-badge {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 6px 13px;
      border-radius: 999px;
      font-size: 12.5px;
      font-weight: 600;
      border: 1px solid transparent;
      white-space: nowrap;
      flex-shrink: 0;
    }
    .ball-badge-time {
      font-weight: 400;
      opacity: 0.85;
    }

    .summary-grid {
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
      gap: 16px;
      background: #0d121c;
      border: 1px solid #1c2636;
      border-radius: 10px;
      padding: 12px 15px;
    }
    .summary-grid.single {
      grid-template-columns: 1fr;
    }
    .summary-col + .summary-col {
      border-left: 1px solid #1b2535;
      padding-left: 16px;
    }
    .sum-item-label {
      font-size: 11.5px;
      font-weight: 650;
      letter-spacing: 0.01em;
      color: #8b9bb0;
      margin-bottom: 4px;
    }
    .sum-item-text {
      font-size: 13.8px;
      line-height: 1.5;
      color: #e6eef8;
      word-break: break-word;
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
    .op-note-strip.is-timeout-strip {
      background: #271d0c;
      border-color: #6b4c14;
      color: #f8d486;
    }

    .back-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 14px;
      flex-wrap: wrap;
    }
    .back-left {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
      min-width: 0;
    }
    .back-btn {
      background: #161e2d;
      border: 1px solid #283548;
      color: #c9d1d9;
      padding: 6px 13px;
      border-radius: 8px;
      font-size: 12.5px;
      font-weight: 550;
      cursor: pointer;
    }
    .back-btn:hover {
      border-color: #465a78;
      color: #f0f6fc;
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
      max-width: 100%;
      min-width: 0;
    }
    .link-url {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      min-width: 0;
    }
    .copy-btn {
      background: #1d283a;
      border: 1px solid #33445e;
      color: #e6edf3;
      padding: 4px 10px;
      border-radius: 6px;
      font-size: 12px;
      cursor: pointer;
      white-space: nowrap;
      flex-shrink: 0;
    }
    .copy-btn:hover {
      border-color: #4e678c;
    }

    .room-workspace {
      display: grid;
      grid-template-columns: minmax(0, 1fr) 400px;
      grid-template-areas:
        "header side"
        "feed   side";
      gap: 16px 20px;
      align-items: start;
    }
    .room-workspace.is-done {
      grid-template-columns: minmax(0, 1fr);
      grid-template-areas:
        "header"
        "feed";
    }
    .room-header-area {
      grid-area: header;
      min-width: 0;
    }
    .room-feed-area {
      grid-area: feed;
      min-width: 0;
    }
    .room-side-col {
      grid-area: side;
      min-width: 0;
      position: sticky;
      top: 64px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .room-header-card {
      background: #121824;
      border: 1px solid #232f42;
      border-radius: 14px;
      padding: 14px 16px;
    }
    .room-header-title {
      font-size: 18px;
      font-weight: 700;
      color: #f0f6fc;
      margin: 0 0 10px 0;
      line-height: 1.34;
      word-break: break-word;
    }
    .banner-now {
      border-radius: 10px;
      padding: 9px 13px;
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
      gap: 11px;
      min-width: 0;
      flex: 1 1 170px;
    }
    .banner-title {
      font-size: 14px;
      font-weight: 650;
    }
    .banner-hint {
      font-size: 12.5px;
      opacity: 0.9;
      margin-top: 2px;
    }
    .banner-timer {
      font-size: 14px;
      font-weight: 650;
      padding: 3px 10px;
      border-radius: 8px;
      background: rgba(0, 0, 0, 0.24);
      flex-shrink: 0;
    }

    .timeline {
      display: flex;
      flex-direction: column;
      gap: 12px;
    }
    .composer-collapsed-bar {
      display: none;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      background: #121824;
      border: 1px solid #283548;
      border-radius: 11px;
      padding: 8px 12px;
    }
    .composer-open-btn {
      background: #0f766e;
      border: 1px solid #14b8a6;
      color: #f0fdfa;
      font-weight: 600;
      font-size: 12.5px;
      border-radius: 8px;
      padding: 6px 13px;
      cursor: pointer;
      white-space: nowrap;
    }
    .composer-collapsed-hint {
      font-size: 12px;
      color: #8b9bb0;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      min-width: 0;
    }
    .composer-collapse-btn {
      display: none;
      background: transparent;
      border: 1px solid #2d3c52;
      color: #9fb0c7;
      border-radius: 6px;
      font-size: 11.5px;
      padding: 2px 8px;
      cursor: pointer;
    }
    .composer-card {
      background: #121824;
      border: 1px solid #283548;
      border-radius: 13px;
      padding: 14px 16px;
      margin-bottom: 0;
      position: relative;
    }
    .composer-card.is-closed-unsent {
      border-color: #6b4c14;
      background: #161821;
    }
    .closed-unsent-notice {
      font-size: 12.5px;
      font-weight: 600;
      color: #ffb4a8;
      background: rgba(127, 29, 29, 0.28);
      border: 1px solid #6f2b2b;
      border-radius: 8px;
      padding: 7px 10px;
      margin-bottom: 9px;
    }
    .composer-input-wrap {
      position: relative;
    }
    .mention-chips {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
      margin-bottom: 8px;
    }
    .mention-chip-btn {
      background: #151f2e;
      border: 1px solid #2a3950;
      color: #c9d4e4;
      border-radius: 999px;
      padding: 2px 9px;
      font-size: 11.5px;
      cursor: pointer;
    }
    .mention-chip-btn:hover:not(:disabled) {
      border-color: #4c6487;
      color: #f0f6fc;
    }
    .mention-chip-btn:disabled {
      opacity: 0.5;
      cursor: default;
    }
    .mention-menu {
      position: absolute;
      left: 0;
      right: 0;
      top: calc(100% + 4px);
      background: #151e2e;
      border: 1px solid #354763;
      border-radius: 10px;
      padding: 5px;
      z-index: 30;
      box-shadow: 0 10px 26px rgba(0, 0, 0, 0.48);
      display: flex;
      flex-direction: column;
      gap: 2px;
    }
    .mention-menu.hidden {
      display: none;
    }
    .mention-option {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      background: transparent;
      border: none;
      color: #e6edf3;
      padding: 7px 10px;
      border-radius: 7px;
      cursor: pointer;
      text-align: left;
      font-size: 12.5px;
    }
    .mention-option.active, .mention-option:hover {
      background: #213049;
    }
    .mention-opt-handle {
      font-weight: 650;
    }
    .composer-target-tag {
      font-size: 12px;
      color: #9fb0c7;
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
      flex-wrap: wrap;
      min-width: 0;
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
      font-size: 13px;
      color: #d0d8e4;
      line-height: 1.56;
      word-break: break-word;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .raw-h {
      font-size: 13.8px;
      font-weight: 700;
      color: #f0f6fc;
      margin: 6px 0 2px 0;
    }
    .raw-p {
      margin: 0;
      white-space: pre-wrap;
    }
    .raw-li {
      margin: 0;
      padding-left: 14px;
      position: relative;
      white-space: pre-wrap;
    }
    .raw-li::before {
      content: "•";
      position: absolute;
      left: 2px;
      color: #58a6ff;
    }
    .raw-ol {
      margin: 0;
      display: flex;
      align-items: baseline;
      gap: 7px;
      white-space: pre-wrap;
    }
    .raw-ol-num {
      color: #79c0ff;
      font-size: 12.5px;
      font-weight: 650;
      flex-shrink: 0;
    }
    .raw-ol-body {
      min-width: 0;
      flex: 1 1 auto;
    }
    .raw-pre {
      margin: 4px 0;
      padding: 10px 12px;
      background: #080c12;
      border: 1px solid #1e293b;
      border-radius: 8px;
      overflow-x: auto;
      font-size: 12px;
      line-height: 1.48;
      color: #dbe6f5;
      white-space: pre;
    }
    .raw-inline-code {
      background: #161f2e;
      border: 1px solid #27354c;
      border-radius: 5px;
      padding: 1px 5px;
      font-size: 12px;
      color: #cae8ff;
    }
    .raw-strong {
      color: #f0f6fc;
      font-weight: 650;
    }

    .proj-kind-pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 11.5px;
      font-weight: 650;
      background: #132a2e;
      border: 1px solid #1f6b73;
      color: #7ef2e0;
      margin-right: 8px;
      vertical-align: middle;
    }
    .cli-sse-dot {
      display: inline-block;
      font-size: 10.5px;
      font-weight: 650;
      padding: 1px 6px;
      border-radius: 999px;
      background: #0f291a;
      border: 1px solid #236638;
      color: #7ee787;
      margin-left: 2px;
    }
    .project-map-card {
      background: #121824;
      border: 1px solid #232f42;
      border-radius: 14px;
      padding: 14px 16px;
      margin-top: 14px;
    }
    .project-header-actions {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      margin-top: 10px;
      padding-top: 10px;
      border-top: 1px solid #1e293b;
    }
    .project-pause-controls {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      min-width: 0;
    }
    .pause-reason-input {
      background: #0b0f17;
      border: 1px solid #273549;
      border-radius: 8px;
      padding: 5px 10px;
      color: #e6edf3;
      font-family: inherit;
      font-size: 12.5px;
      width: 240px;
      max-width: 100%;
    }
    .pause-reason-input:focus {
      outline: none;
      border-color: #e3b341;
    }
    .project-goal-box {
      background: #0d131f;
      border: 1px solid #1f2d42;
      border-radius: 11px;
      padding: 11px 14px;
      margin-bottom: 12px;
    }
    .project-goal-head {
      font-size: 11.5px;
      font-weight: 650;
      color: #8b9bb0;
      margin-bottom: 4px;
    }
    .project-goal-line {
      font-size: 13.8px;
      color: #e6eef8;
      margin: 0;
      line-height: 1.48;
      word-break: break-word;
      font-weight: 550;
    }
    details.goal-spec-details {
      margin-top: 9px;
      background: #090e17;
      border: 1px solid #1b273a;
      border-radius: 9px;
      padding: 8px 12px;
    }
    details.goal-spec-details summary {
      font-size: 12px;
      color: #9fb0c7;
      cursor: pointer;
      user-select: none;
      font-weight: 600;
    }
    details.goal-spec-details[open] summary {
      color: #dbe7f5;
      margin-bottom: 8px;
      padding-bottom: 6px;
      border-bottom: 1px solid #192436;
    }
    .project-artifacts-card {
      background: #121824;
      border: 1px solid #232f42;
      border-radius: 14px;
      padding: 14px 16px;
      margin-top: 14px;
    }
    .artifacts-head-right {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .artifact-list {
      display: flex;
      flex-direction: column;
      gap: 9px;
      margin-top: 10px;
    }
    .artifact-item {
      background: #0d121c;
      border: 1px solid #1e2a3d;
      border-radius: 11px;
      padding: 11px 13px;
      min-width: 0;
    }
    .artifact-item.is-art-verified {
      border-left: 3px solid #3fb950;
    }
    .artifact-item.is-art-ready {
      border-left: 3px solid #2dd4bf;
    }
    .artifact-item.is-art-in_progress {
      border-left: 3px solid #58a6ff;
    }
    .artifact-item.is-art-planned {
      border-left: 3px solid #64748b;
    }
    .artifact-item-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
    }
    .artifact-title-row {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      min-width: 0;
    }
    .artifact-title {
      font-size: 13.5px;
      font-weight: 650;
      color: #f0f6fc;
      word-break: break-word;
    }
    .artifact-key-pill {
      font-size: 11.5px;
      color: #9fb0c7;
      background: #141d2c;
      border: 1px solid #26354d;
      border-radius: 6px;
      padding: 1px 6px;
      min-width: 0;
      max-width: 100%;
      overflow-wrap: anywhere;
      word-break: break-word;
    }
    .artifact-loc-pill {
      font-size: 11.5px;
      color: #79c0ff;
      background: #101d30;
      border: 1px solid #1f3d66;
      border-radius: 6px;
      padding: 1px 7px;
      min-width: 0;
      max-width: 100%;
      overflow-wrap: anywhere;
      word-break: break-all;
    }
    .artifact-meta-right {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      min-width: 0;
      max-width: 100%;
    }
    .artifact-summary {
      font-size: 13px;
      color: #c9d4e4;
      line-height: 1.46;
      margin-top: 6px;
      word-break: break-word;
    }
    .artifact-details-bar {
      display: flex;
      align-items: center;
      justify-content: flex-end;
      gap: 8px;
      margin-bottom: 6px;
    }
    .room-version-strip {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px 12px;
      flex-wrap: wrap;
      margin-top: 10px;
      padding: 8px 11px;
      background: #0d1320;
      border: 1px solid #1f2e45;
      border-radius: 10px;
      font-size: 12px;
    }
    .comm-chapter .room-version-strip {
      margin-top: 0;
      margin-bottom: 10px;
    }
    .version-chips-group {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      flex-wrap: wrap;
      min-width: 0;
    }
    .version-chip {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-size: 11.5px;
      font-weight: 600;
      padding: 2px 8px;
      border-radius: 7px;
      background: #141d2d;
      border: 1px solid #283852;
      color: #cfe0f5;
      word-break: break-word;
    }
    .version-chip.is-head {
      background: #102033;
      border-color: #214975;
      color: #8cc6ff;
    }
    .version-chip.is-verified,
    .version-chip.is-reviewed {
      background: #0e2418;
      border-color: #216137;
      color: #85ed92;
    }
    .version-chip.is-stale {
      background: #271b0d;
      border-color: #7c5616;
      color: #f6cf7d;
    }
    .version-chip.is-pending {
      background: #151e2c;
      border-color: #30415c;
      color: #a9bbd3;
    }
    .version-chip.is-verif {
      background: #111c29;
      border-color: #253b54;
      color: #b8cde8;
      font-weight: 550;
    }
    .turn-version-bar {
      display: flex;
      align-items: center;
      gap: 7px;
      flex-wrap: wrap;
      margin-top: 7px;
      margin-bottom: 2px;
    }
    .turn-question-box {
      background: #101929;
      border: 1px solid #263854;
      border-radius: 10px;
      padding: 9px 12px;
      margin-top: 8px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .turn-question-rec {
      color: #f0b44c;
      font-size: 12.5px;
      font-weight: 600;
      line-height: 1.4;
    }
    .turn-question-opts {
      margin: 0;
      padding-left: 18px;
      color: #c9d4e5;
      font-size: 12.5px;
      line-height: 1.45;
      display: flex;
      flex-direction: column;
      gap: 3px;
    }
    .room-findings-card {
      background: #111826;
      border: 1px solid #24334a;
      border-radius: 13px;
      padding: 12px 15px;
      margin-top: 12px;
    }
    .comm-chapter .room-findings-card {
      margin-top: 0;
      margin-bottom: 12px;
      background: #0b101a;
      border-color: #1e2c42;
    }
    .findings-list {
      display: flex;
      flex-direction: column;
      gap: 8px;
      margin-top: 9px;
    }
    .finding-item {
      background: #0c111b;
      border: 1px solid #1e2a3d;
      border-radius: 10px;
      padding: 9px 12px;
    }
    .finding-item.is-finding-open-blocking {
      border-left: 3px solid #e3b341;
      background: #141210;
    }
    .finding-item.is-finding-open-nonblocking {
      border-left: 3px solid #6e7681;
    }
    .finding-item.is-finding-addressed {
      border-left: 3px solid #58a6ff;
      background: #0d1522;
    }
    .finding-item.is-finding-verified {
      border-left: 3px solid #3fb950;
    }
    .finding-item.is-finding-dismissed {
      border-left: 3px solid #4b5563;
      opacity: 0.86;
    }
    .finding-sev-pill {
      font-size: 10.8px;
      font-weight: 700;
      padding: 1px 6px;
      border-radius: 5px;
      text-transform: uppercase;
      letter-spacing: 0.02em;
    }
    .finding-sev-pill.is-blocking {
      background: #2b1d11;
      border: 1px solid #8a571c;
      color: #f7c873;
    }
    .finding-sev-pill.is-non-blocking {
      background: #161f2d;
      border: 1px solid #2e4059;
      color: #9fb2ca;
    }
    .finding-resolution {
      font-size: 12.5px;
      color: #c5d3e6;
      line-height: 1.45;
      margin-top: 5px;
      word-break: break-word;
    }
    .stat-pill.is-addressed-pill {
      background: #102036;
      border-color: #255285;
      color: #8cc6ff;
    }
    .stat-pill.is-ok-pill {
      background: #0e2418;
      border-color: #216137;
      color: #85ed92;
    }
    .room-foot-right {
      display: inline-flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }
    .map-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
      margin-bottom: 8px;
    }
    .map-title {
      font-size: 14.5px;
      font-weight: 700;
      color: #f0f6fc;
      margin: 0;
    }
    .map-progress-track {
      width: 100%;
      height: 7px;
      background: #0b0f17;
      border: 1px solid #1e293b;
      border-radius: 999px;
      overflow: hidden;
      margin-bottom: 12px;
    }
    .map-progress-fill {
      height: 100%;
      background: linear-gradient(90deg, #238636, #2dd4bf);
      border-radius: 999px;
      transition: width 0.2s ease;
    }
    .map-checklist {
      display: flex;
      flex-direction: column;
      gap: 6px;
      margin-top: 6px;
    }
    .map-check-row {
      display: flex;
      align-items: flex-start;
      gap: 8px;
      font-size: 13.2px;
      line-height: 1.45;
      color: #e6eef8;
      word-break: break-word;
    }
    .map-check-row.is-done-item {
      color: #b9d3c3;
    }
    .map-check-row.is-current-stage {
      color: #7ef2e0;
      font-weight: 600;
    }
    .map-check-icon {
      flex-shrink: 0;
      font-weight: 700;
      width: 16px;
    }
    .map-check-row.is-done-item .map-check-icon {
      color: #3fb950;
    }
    .map-check-row.is-rem-item .map-check-icon {
      color: #58a6ff;
    }
    .map-deferred-box {
      margin-top: 12px;
      padding-top: 10px;
      border-top: 1px solid #1c2636;
    }
    .map-deferred-row {
      font-size: 12.8px;
      color: #d9c8a9;
      margin-top: 5px;
      line-height: 1.45;
      word-break: break-word;
    }

    /* Outcome-driven project roadmap (/p/<id> and /) */
    .rm-pills-row {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
    }
    .rm-pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 11.6px;
      font-weight: 600;
      border: 1px solid #283548;
      background: #151d2c;
      color: #b7c5d8;
      min-width: 0;
      max-width: 100%;
      overflow-wrap: anywhere;
      word-break: break-word;
    }
    .rm-pill.is-done {
      background: rgba(63, 185, 80, 0.12);
      border-color: rgba(63, 185, 80, 0.36);
      color: #56d364;
    }
    .rm-pill.is-focus {
      background: rgba(88, 166, 255, 0.14);
      border-color: rgba(88, 166, 255, 0.42);
      color: #79c0ff;
    }
    .rm-pill.is-parallel {
      background: rgba(45, 212, 191, 0.13);
      border-color: rgba(45, 212, 191, 0.42);
      color: #5eead4;
    }
    .rm-pill.is-blocked {
      background: rgba(210, 153, 34, 0.13);
      border-color: rgba(210, 153, 34, 0.4);
      color: #e3b341;
    }
    .rm-pill.is-sketch {
      background: rgba(188, 140, 255, 0.12);
      border-color: rgba(188, 140, 255, 0.36);
      color: #d2a8ff;
    }
    .rm-pill.is-deferred {
      background: rgba(100, 116, 139, 0.14);
      border-color: rgba(100, 116, 139, 0.38);
      color: #94a3b8;
    }
    .outcomes-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(min(230px, 100%), 1fr));
      gap: 11px;
      margin-bottom: 14px;
    }
    .outcome-card {
      background: #141c2b;
      border: 1px solid #243247;
      border-radius: 10px;
      padding: 11px 13px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      gap: 8px;
      cursor: pointer;
      min-width: 0;
      text-align: left;
    }
    .outcome-card:hover {
      border-color: #415a80;
    }
    .outcome-card.is-done {
      background: #111b22;
      border-color: rgba(63, 185, 80, 0.36);
    }
    .outcome-card.is-in-progress {
      background: #152238;
      border-color: #58a6ff;
      box-shadow: 0 0 0 1px rgba(88, 166, 255, 0.24);
    }
    .outcome-card.is-ready {
      background: #122229;
      border-color: rgba(45, 212, 191, 0.45);
    }
    .outcome-card.is-sketch {
      background: #141827;
      border-color: rgba(188, 140, 255, 0.38);
    }
    .outcome-card.is-deferred {
      background: #111520;
      border-color: #232d3f;
      opacity: 0.88;
    }
    .outcome-card.is-selected-outcome {
      outline: 2px solid #79c0ff;
      outline-offset: 1px;
    }
    .outcome-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      flex-wrap: wrap;
    }
    .outcome-num {
      font-size: 11px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: #8b9bb4;
    }
    .outcome-title {
      font-size: 13.5px;
      font-weight: 700;
      color: #f0f6fc;
      line-height: 1.32;
      margin: 4px 0;
      overflow-wrap: anywhere;
    }
    .outcome-result {
      font-size: 12.2px;
      color: #b9c7da;
      line-height: 1.4;
      overflow-wrap: anywhere;
    }
    .outcome-check {
      font-size: 11.4px;
      color: #8fa3bf;
      background: rgba(11, 15, 23, 0.58);
      border: 1px solid #1f2b3e;
      border-radius: 7px;
      padding: 6px 8px;
      line-height: 1.36;
      overflow-wrap: anywhere;
    }
    .outcome-check-label {
      color: #9ecbff;
      font-weight: 600;
    }
    .outcome-foot {
      display: flex;
      flex-direction: column;
      gap: 5px;
    }
    .outcome-mini-bar {
      height: 5px;
      background: #0b0f17;
      border-radius: 999px;
      overflow: hidden;
    }
    .outcome-mini-fill {
      height: 100%;
      border-radius: 999px;
      background: #58a6ff;
    }
    .outcome-mini-fill.is-done {
      background: #3fb950;
    }
    .outcome-mini-fill.is-ready {
      background: #2dd4bf;
    }
    .outcome-stats {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      flex-wrap: wrap;
      font-size: 11.3px;
      color: #8b9bb4;
      min-width: 0;
    }
    .outcome-stats > span {
      min-width: 0;
      max-width: 100%;
      overflow-wrap: anywhere;
      word-break: break-word;
    }
    .outcome-stat-parallel {
      color: #5eead4;
      font-weight: 650;
      min-width: 0;
      overflow-wrap: anywhere;
    }
    .outcome-stat-warn {
      color: #e3b341;
      font-weight: 600;
      min-width: 0;
      overflow-wrap: anywhere;
    }
    .outcome-stat-sketch {
      color: #d2a8ff;
      font-weight: 600;
      min-width: 0;
      overflow-wrap: anywhere;
    }

    .streams-box {
      background: #0d131f;
      border: 1px solid #1e2a3d;
      border-radius: 10px;
      padding: 12px 14px;
      margin-bottom: 14px;
      min-width: 0;
    }
    .streams-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      margin-bottom: 10px;
    }
    .streams-title {
      font-size: 13.3px;
      font-weight: 700;
      color: #e6edf3;
    }
    .legend-row {
      display: flex;
      gap: 10px;
      flex-wrap: wrap;
      font-size: 11.3px;
      color: #95a5bd;
    }
    .legend-item {
      display: inline-flex;
      align-items: center;
      gap: 5px;
    }
    .lg-dot {
      width: 9px;
      height: 9px;
      border-radius: 3px;
      display: inline-block;
      flex-shrink: 0;
    }
    .lane-row {
      display: grid;
      grid-template-columns: 185px minmax(0, 1fr);
      gap: 12px;
      align-items: stretch;
      padding: 9px 0;
      border-top: 1px solid #182233;
      min-width: 0;
    }
    .lane-row:first-of-type {
      border-top: none;
      padding-top: 2px;
    }
    .lane-label {
      background: #121a29;
      border: 1px solid #202e45;
      border-radius: 8px;
      padding: 8px 10px;
      display: flex;
      flex-direction: column;
      justify-content: center;
      gap: 3px;
      min-width: 0;
    }
    .lane-name {
      font-size: 12.4px;
      font-weight: 700;
      color: #e6edf3;
      overflow-wrap: anywhere;
    }
    .lane-sub {
      font-size: 11px;
      color: #9fb0c7;
      overflow-wrap: anywhere;
    }
    .lane-sub.is-done { color: #7ee787; }
    .lane-sub.is-focus { color: #79c0ff; }
    .lane-sub.is-teal { color: #5eead4; }
    .lane-sub.is-amber { color: #e3b341; }
    .lane-flow {
      display: flex;
      align-items: stretch;
      gap: 8px;
      flex-wrap: wrap;
      min-width: 0;
    }
    .flow-node {
      background: #141d2d;
      border: 1px solid #29384f;
      border-radius: 8px;
      padding: 7px 10px;
      flex: 1 1 185px;
      min-width: 0;
      cursor: pointer;
    }
    .flow-node:hover {
      border-color: #476288;
    }
    .flow-node.is-done {
      background: rgba(63, 185, 80, 0.07);
      border-color: rgba(63, 185, 80, 0.34);
    }
    .flow-node.is-in-progress {
      background: rgba(88, 166, 255, 0.13);
      border-color: #58a6ff;
      box-shadow: 0 0 0 1px rgba(88, 166, 255, 0.22);
    }
    .flow-node.is-ready {
      background: rgba(45, 212, 191, 0.11);
      border-color: #2dd4bf;
      box-shadow: 0 0 0 1px rgba(45, 212, 191, 0.18);
    }
    .flow-node.is-blocked {
      background: #121722;
      border-color: #2b3547;
      border-style: dashed;
    }
    .flow-node.is-sketch {
      background: #141726;
      border-color: rgba(188, 140, 255, 0.42);
      border-style: dashed;
    }
    .flow-node.is-deferred {
      background: #10141e;
      border-color: #242f42;
      opacity: 0.85;
    }
    .fn-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      flex-wrap: wrap;
      font-size: 11px;
      margin-bottom: 3px;
    }
    .fn-id {
      font-weight: 700;
      color: #8b9bb4;
      overflow-wrap: anywhere;
    }
    .fn-state {
      font-weight: 700;
      font-size: 10.6px;
    }
    .fn-state.st-done { color: #56d364; }
    .fn-state.st-work { color: #79c0ff; }
    .fn-state.st-ready { color: #5eead4; }
    .fn-state.st-wait { color: #e3b341; }
    .fn-state.st-sketch { color: #d2a8ff; }
    .fn-state.st-deferred { color: #94a3b8; }
    .fn-title {
      font-size: 12.1px;
      font-weight: 600;
      color: #e6edf3;
      line-height: 1.32;
      overflow-wrap: anywhere;
    }
    .fn-dep {
      margin-top: 4px;
      font-size: 10.8px;
      color: #8b9bb4;
      overflow-wrap: anywhere;
    }

    .roadmap-steps-box {
      background: #0e1421;
      border: 1px solid #1e2a3d;
      border-radius: 11px;
      padding: 12px 14px;
      min-width: 0;
    }
    .roadmap-filter-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      margin-bottom: 11px;
      padding-bottom: 10px;
      border-bottom: 1px solid #1e293b;
    }
    .roadmap-steps-title {
      font-size: 13.8px;
      font-weight: 700;
      color: #f0f6fc;
      margin: 0;
    }
    .roadmap-filter-chips {
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
    }
    .f-chip {
      background: #141c2b;
      border: 1px solid #25344d;
      color: #9fb0c7;
      border-radius: 999px;
      padding: 4px 11px;
      font-size: 11.8px;
      font-weight: 600;
      cursor: pointer;
      max-width: 100%;
      overflow-wrap: anywhere;
      text-align: left;
    }
    .f-chip:hover {
      border-color: #3d567c;
      color: #e6edf3;
    }
    .f-chip.is-active {
      background: #1c2f4d;
      border-color: #58a6ff;
      color: #f0f6fc;
    }
    .f-chip.is-outcome-chip {
      background: #1d2b45;
      border-color: #79c0ff;
      color: #d2e9ff;
    }
    .roadmap-group-caption {
      font-size: 11.4px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: #8fa3bf;
      margin: 10px 0 6px;
    }
    .collapsed-done-bar {
      background: #0e171d;
      border: 1px solid rgba(63, 185, 80, 0.3);
      border-radius: 9px;
      padding: 8px 12px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      color: #9fb0c7;
      font-size: 12.2px;
      margin-bottom: 8px;
      cursor: pointer;
      width: 100%;
      text-align: left;
    }
    .collapsed-done-bar.is-waiting-bar {
      background: #121826;
      border-color: rgba(210, 153, 34, 0.34);
      margin-top: 8px;
      margin-bottom: 0;
    }
    .collapsed-done-strong {
      color: #56d364;
      font-weight: 700;
    }
    .collapsed-wait-strong {
      color: #e3b341;
      font-weight: 700;
    }
    .step-list {
      display: flex;
      flex-direction: column;
      gap: 9px;
    }
    .step-card {
      background: #131b2a;
      border: 1px solid #233148;
      border-left: 4px solid #3b5275;
      border-radius: 10px;
      padding: 10px 13px;
      min-width: 0;
    }
    .step-card.is-done {
      border-color: rgba(63, 185, 80, 0.34);
      border-left-color: #3fb950;
      background: #101920;
    }
    .step-card.is-in-progress {
      border-color: #2f4b73;
      border-left-color: #58a6ff;
      background: #141f33;
    }
    .step-card.is-ready {
      border-color: rgba(45, 212, 191, 0.35);
      border-left-color: #2dd4bf;
    }
    .step-card.is-blocked {
      border-left-color: #d29922;
      background: #111723;
    }
    .step-card.is-sketch {
      border-left-color: #bc8cff;
      background: #131826;
    }
    .step-card.is-deferred {
      border-left-color: #64748b;
      background: #101520;
      opacity: 0.9;
    }
    .step-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
      margin-bottom: 8px;
      min-width: 0;
    }
    .step-head-left {
      display: flex;
      align-items: center;
      gap: 7px;
      flex-wrap: wrap;
      min-width: 0;
      max-width: 100%;
    }
    .step-id {
      background: #0b0f17;
      border: 1px solid #2b3c56;
      color: #9ecbff;
      font-weight: 700;
      font-size: 11.6px;
      padding: 2px 7px;
      border-radius: 6px;
      min-width: 0;
      max-width: 100%;
      overflow-wrap: anywhere;
      word-break: break-word;
    }
    .step-title {
      font-size: 13.5px;
      font-weight: 700;
      color: #f0f6fc;
      min-width: 0;
      max-width: 100%;
      overflow-wrap: anywhere;
      word-break: break-word;
    }
    .track-tag {
      font-size: 11px;
      font-weight: 600;
      color: #9fb0c7;
      background: #1a2436;
      border: 1px solid #2a3a54;
      padding: 2px 8px;
      border-radius: 6px;
      min-width: 0;
      max-width: 100%;
      overflow-wrap: anywhere;
      word-break: break-word;
    }
    .step-deps-row {
      display: flex;
      align-items: center;
      gap: 5px;
      flex-wrap: wrap;
      font-size: 11.1px;
      color: #8fa3bf;
      min-width: 0;
      max-width: 100%;
    }
    .dep-chip {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 2px 7px;
      border-radius: 5px;
      font-size: 11px;
      font-weight: 600;
      background: #0d131f;
      border: 1px solid #263449;
      color: #b7c5d8;
      min-width: 0;
      max-width: 100%;
      overflow-wrap: anywhere;
      word-break: break-word;
    }
    .dep-chip.is-met {
      border-color: rgba(63, 185, 80, 0.38);
      color: #7ee787;
    }
    .dep-chip.is-wait {
      border-color: rgba(210, 153, 34, 0.45);
      color: #e3b341;
    }
    .dep-chip.is-art {
      border-color: rgba(88, 166, 255, 0.4);
      color: #79c0ff;
    }
    .value-check-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 9px;
    }
    .vc-box {
      background: #0c111b;
      border: 1px solid #1d283a;
      border-radius: 8px;
      padding: 8px 10px;
      min-width: 0;
    }
    .vc-box.is-check {
      border-color: rgba(45, 212, 191, 0.25);
    }
    .vc-box.is-evidence {
      border-color: rgba(63, 185, 80, 0.35);
      background: #0b1414;
    }
    .vc-box.is-defer-reason {
      border-color: rgba(210, 153, 34, 0.35);
      background: #13110d;
    }
    .vc-label {
      font-size: 10.8px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: #79c0ff;
      margin-bottom: 3px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      flex-wrap: wrap;
    }
    .vc-box.is-check .vc-label { color: #5eead4; }
    .vc-box.is-evidence .vc-label { color: #56d364; }
    .vc-box.is-defer-reason .vc-label { color: #e3b341; }
    .vc-text {
      font-size: 12.4px;
      color: #d7e2f0;
      line-height: 1.42;
      overflow-wrap: anywhere;
    }
    .vc-subcheck {
      margin-top: 5px;
      padding-top: 5px;
      border-top: 1px solid #1b2838;
      font-size: 11.4px;
      color: #93a7c2;
      line-height: 1.36;
      overflow-wrap: anywhere;
    }

    .home-roadmap-box {
      margin-top: 10px;
      background: #0d131f;
      border: 1px solid #1e293b;
      border-radius: 10px;
      padding: 10px 12px;
      min-width: 0;
    }
    .home-roadmap-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 11.6px;
      color: #9fb0c7;
      margin-bottom: 8px;
    }
    .home-roadmap-head > span {
      min-width: 0;
      max-width: 100%;
      overflow-wrap: anywhere;
    }
    .home-roadmap-head-title {
      font-weight: 700;
      color: #dbe7f5;
    }
    .milestone-segmented {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 7px;
      margin-bottom: 8px;
    }
    .seg-item {
      background: #121a29;
      border: 1px solid #223047;
      border-radius: 7px;
      padding: 7px 9px;
      font-size: 11.4px;
      min-width: 0;
    }
    .seg-item.is-done {
      border-color: rgba(63, 185, 80, 0.42);
      background: rgba(63, 185, 80, 0.08);
    }
    .seg-item.is-in-progress {
      border-color: #58a6ff;
      background: rgba(88, 166, 255, 0.12);
    }
    .seg-item.is-ready {
      border-color: rgba(45, 212, 191, 0.45);
      background: rgba(45, 212, 191, 0.09);
    }
    .seg-item.is-sketch {
      border-color: rgba(188, 140, 255, 0.4);
      background: rgba(188, 140, 255, 0.07);
    }
    .seg-item.is-deferred {
      opacity: 0.82;
    }
    .seg-top {
      font-weight: 700;
      color: #f0f6fc;
      margin-bottom: 2px;
      overflow-wrap: anywhere;
      line-height: 1.3;
    }
    .seg-sub {
      font-size: 10.8px;
      color: #95a5bd;
      overflow-wrap: anywhere;
      line-height: 1.3;
    }
    .home-roadmap-foot {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 12px;
      color: #9fb0c7;
      padding-top: 7px;
      border-top: 1px solid #1b2638;
    }
    .home-roadmap-now {
      min-width: 0;
      overflow-wrap: anywhere;
    }
    .home-roadmap-now-strong {
      color: #e6edf3;
      font-weight: 650;
    }
    .review-tabs-bar {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
      margin-bottom: 12px;
    }
    .review-tab-btn {
      background: #121824;
      border: 1px solid #263346;
      color: #9fb0c7;
      font-size: 12.5px;
      font-weight: 600;
      padding: 6px 12px;
      border-radius: 9px;
      cursor: pointer;
    }
    .review-tab-btn:hover {
      color: #f0f6fc;
      border-color: #3e5270;
    }
    .review-tab-btn.active {
      background: #1b283d;
      border-color: #388bfd;
      color: #f0f6fc;
    }
    .archive-view-banner {
      background: #141d2b;
      border: 1px solid #2b3d59;
      color: #b7c9e2;
      border-radius: 10px;
      padding: 8px 12px;
      font-size: 12.5px;
      margin-bottom: 12px;
    }
    .comm-chapters-stack {
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .comm-chapter {
      background: #0e1420;
      border: 1px solid #223047;
      border-radius: 14px;
      padding: 14px 16px;
    }
    .comm-chapter.is-active-chapter {
      background: #101827;
      border-color: #2f5685;
    }
    .comm-chapter-head {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
      margin-bottom: 12px;
      padding-bottom: 10px;
      border-bottom: 1px solid #1c283b;
    }
    .comm-chapter-title-wrap {
      min-width: 0;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .comm-chapter-title-row {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .comm-chapter-title {
      font-size: 15px;
      font-weight: 700;
      color: #f0f6fc;
      margin: 0;
    }
    .comm-chapter-topic {
      font-size: 12.8px;
      color: #b9c9de;
      line-height: 1.42;
      word-break: break-word;
    }
    .comm-chapter-meta {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 12px;
      color: #8b9bb0;
    }
    .comm-between-block {
      background: #101924;
      border: 1px dashed #29435c;
      border-radius: 12px;
      padding: 12px 14px;
    }
    .comm-between-head {
      font-size: 12px;
      font-weight: 650;
      color: #8fb4d8;
      margin-bottom: 9px;
    }
    .live-turn-strip {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      border-radius: 10px;
      padding: 10px 13px;
      border: 1px solid #2a3a52;
      background: #121b2b;
    }
    .live-turn-left {
      display: flex;
      align-items: flex-start;
      gap: 9px;
      min-width: 0;
    }
    .live-turn-title {
      font-size: 13px;
      font-weight: 650;
      line-height: 1.38;
    }
    .live-turn-sub {
      font-size: 12.3px;
      opacity: 0.9;
      margin-top: 2px;
      line-height: 1.42;
      word-break: break-word;
    }

    .create-trigger-group {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .create-btn-primary {
      background: #0f766e;
      border: 1px solid #14b8a6;
      color: #f0fdfa;
      font-weight: 600;
      font-size: 12.5px;
      border-radius: 8px;
      padding: 6px 13px;
      cursor: pointer;
      white-space: nowrap;
    }
    .create-btn-primary:hover {
      background: #115e59;
      border-color: #2dd4bf;
    }
    .create-btn-secondary {
      background: #182234;
      border: 1px solid #30425d;
      color: #dbe7f5;
      font-weight: 600;
      font-size: 12.5px;
      border-radius: 8px;
      padding: 6px 13px;
      cursor: pointer;
      white-space: nowrap;
    }
    .create-btn-secondary:hover {
      background: #202d44;
      border-color: #4b658c;
    }
    .create-panel {
      background: #121824;
      border: 1px solid #2a3a52;
      border-radius: 14px;
      padding: 16px 18px;
      margin-bottom: 20px;
    }
    .create-panel-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
      margin-bottom: 10px;
    }
    .create-mode-tabs {
      display: inline-flex;
      align-items: center;
      background: #0d121c;
      border: 1px solid #253347;
      border-radius: 9px;
      padding: 3px;
      gap: 3px;
      flex-wrap: wrap;
    }
    .create-mode-tab {
      background: transparent;
      border: none;
      color: #93a3b8;
      font-size: 12.5px;
      font-weight: 650;
      padding: 6px 13px;
      border-radius: 7px;
      cursor: pointer;
    }
    .create-mode-tab.active {
      background: #1d2b40;
      color: #f0f6fc;
    }
    .create-mode-desc {
      font-size: 12.5px;
      color: #94a3b8;
      margin-bottom: 12px;
    }
    .create-form-grid {
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
      gap: 12px 14px;
    }
    .create-field {
      display: flex;
      flex-direction: column;
      gap: 5px;
      min-width: 0;
    }
    .create-field.is-full {
      grid-column: 1 / -1;
    }
    .create-label {
      font-size: 12px;
      font-weight: 600;
      color: #b7c5d8;
    }
    .create-input, .create-textarea {
      width: 100%;
      background: #0b0f17;
      border: 1px solid #273549;
      border-radius: 9px;
      padding: 8px 11px;
      color: #e6edf3;
      font-family: inherit;
      font-size: 13px;
      line-height: 1.45;
    }
    .create-textarea {
      min-height: 68px;
      resize: vertical;
    }
    .create-input:focus, .create-textarea:focus {
      outline: none;
      border-color: #2dd4bf;
    }
    .create-foot {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-top: 12px;
      flex-wrap: wrap;
    }
    .create-foot-actions {
      display: inline-flex;
      align-items: center;
      gap: 8px;
    }

    .overview-zone + .overview-zone {
      margin-top: 24px;
    }
    .zone-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      margin-bottom: 10px;
    }
    .zone-title-wrap {
      display: inline-flex;
      align-items: center;
      gap: 9px;
      flex-wrap: wrap;
    }
    .zone-title {
      font-size: 15.5px;
      font-weight: 700;
      color: #e6eef8;
      margin: 0;
    }
    .zone-count-pill {
      font-size: 11.5px;
      font-weight: 600;
      color: #9fb0c7;
      background: #141c2b;
      border: 1px solid #263449;
      border-radius: 999px;
      padding: 2px 9px;
    }
    .zone-empty-card {
      background: #101622;
      border: 1px dashed #28364d;
      border-radius: 13px;
      padding: 15px 18px;
      color: #9fb0c7;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }
    .zone-empty-actions {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }

    .linked-sessions-box {
      margin-top: 10px;
      background: #0c111b;
      border: 1px solid #1c2636;
      border-radius: 10px;
      padding: 9px 12px;
    }
    .linked-sessions-head {
      font-size: 11.5px;
      font-weight: 650;
      color: #8b9bb0;
      margin-bottom: 6px;
    }
    .linked-sessions-empty {
      font-size: 12.5px;
      color: #7d8b9e;
    }
    .linked-sessions-list {
      display: flex;
      align-items: center;
      gap: 7px;
      flex-wrap: wrap;
    }
    .linked-session-chip {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      background: #141d2c;
      border: 1px solid #29384f;
      color: #dbe7f5;
      border-radius: 8px;
      padding: 4px 10px;
      font-size: 12px;
      font-weight: 550;
      cursor: pointer;
      text-align: left;
    }
    .linked-session-chip:hover {
      border-color: #4f6b95;
      background: #1a263a;
    }
    .linked-session-chip.is-done-approved {
      background: #0e2117;
      border-color: #1f5730;
      color: #b7f5be;
    }
    .linked-session-chip.is-done-author {
      background: #231a0f;
      border-color: #6b4c14;
      color: #f6d58e;
    }
    .linked-session-dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: currentColor;
      flex-shrink: 0;
    }

    .onboarding-card {
      background: #111a28;
      border: 1px solid #26435f;
      border-radius: 13px;
      padding: 13px 16px;
      margin-top: 12px;
    }
    .onboarding-head {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      margin-bottom: 10px;
    }
    .onboarding-title {
      font-size: 13.5px;
      font-weight: 700;
      color: #e6f1ff;
      margin: 0;
    }
    .onboarding-sub {
      font-size: 12px;
      color: #8ea3bd;
    }
    .onboarding-grid {
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
      gap: 10px;
    }
    .onboarding-slot {
      background: #0c121d;
      border: 1px solid #202e44;
      border-radius: 10px;
      padding: 10px 12px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
    }
    .onboarding-slot.is-connected {
      border-color: #1f4d32;
      background: #0d1c15;
    }
    .onboarding-role-label {
      font-size: 12.5px;
      font-weight: 600;
      color: #d8e4f2;
    }
    .onboarding-role-state {
      font-size: 12px;
      color: #8b9bb0;
      margin-top: 2px;
    }
    .onboarding-slot.is-connected .onboarding-role-state {
      color: #7ee787;
    }

    @media (max-width: 1120px) {
      .room-workspace {
        grid-template-columns: 1fr;
        grid-template-areas:
          "header"
          "side"
          "feed";
        gap: 12px;
      }
      .room-side-col {
        position: static;
      }
      .room-side-col:not(.is-composer-expanded) .composer-card {
        display: none;
      }
      .room-side-col:not(.is-composer-expanded) .composer-collapsed-bar {
        display: flex;
      }
      .room-side-col.is-composer-expanded .composer-collapse-btn {
        display: inline-block;
      }
    }
    @media (max-width: 640px) {
      .topbar-inner {
        padding: 8px 12px;
      }
      .page {
        padding: 12px 12px 36px;
      }
      .back-row {
        gap: 8px;
        margin-bottom: 10px;
      }
      .back-row .stat-pill,
      .back-row .link-url {
        display: none;
      }
      .back-row .link-box {
        padding: 0;
        background: transparent;
        border: none;
      }
      .back-row .copy-btn {
        padding: 6px 12px;
        border-radius: 8px;
      }
      .room-header-card {
        padding: 11px 13px;
      }
      .room-header-title {
        font-size: 15.5px;
        margin-bottom: 8px;
      }
      .banner-now {
        padding: 8px 11px;
      }
      .banner-title {
        font-size: 13px;
      }
      .banner-timer {
        font-size: 12.5px;
        padding: 2px 8px;
      }
      .ball-badge {
        white-space: normal;
        line-height: 1.3;
      }
    }
    @media (max-width: 740px) {
      .room-top {
        grid-template-columns: 1fr;
        gap: 10px;
      }
      .summary-grid {
        grid-template-columns: 1fr;
        gap: 10px;
      }
      .summary-col + .summary-col {
        border-left: none;
        padding-left: 0;
        border-top: 1px solid #1b2535;
        padding-top: 10px;
      }
      .create-form-grid,
      .onboarding-grid,
      .value-check-grid,
      .lane-row {
        grid-template-columns: 1fr;
      }
      .milestone-segmented {
        grid-template-columns: repeat(2, minmax(0, 1fr));
      }
    }
    @media (max-width: 520px) {
      .flow-node {
        flex: 1 1 100%;
      }
      .outcomes-grid,
      .milestone-segmented {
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
          <nav class="top-screen-nav" id="topScreenNav" aria-label="Экраны панели">
            <button type="button" class="top-screen-btn active" id="navProjectsScreenBtn">Проекты</button>
            <button type="button" class="top-screen-btn" id="navSessionsScreenBtn">Разовые сессии</button>
          </nav>
          <span class="brand-tag" id="topCountTag">загрузка...</span>
        </div>
        <div class="brand-right">
          <span class="top-room-roles" id="topRoomRoles"></span>
          <span class="live-pill offline" id="ssePill" title="Подключение к потоку событий SSE...">
            <span class="live-dot"></span>
            <span id="sseText">Переподключение</span>
          </span>
        </div>
      </div>
    </div>
  </header>

  <main class="page" id="appRoot"></main>

  <script>
    let rooms = [];
    let projects = [];
    let activeRoomDetail = null;
    let activeRoomMissing = false;
    let historyLoadError = "";
    const roomReqCounterById = new Map();
    let activeProjectDetail = null;
    let activeProjectMissing = false;
    let projectLoadError = "";
    const projectReqCounterById = new Map();
    let needsLogin = false;
    let eventSource = null;
    const overviewFilterByScreen = { projects: "active", sessions: "active" };
    let mentionMenuIndex = 0;
    let activeMentionRefreshFn = null;
    const openDetailsKeys = new Set();
    const openArtifactKeys = new Set();
    const closedGoalSpecProjects = new Set();
    const togglingPauseProjectIds = new Set();
    const pauseErrorByProject = new Map();
    const pauseReasonDraftByProject = new Map();
    const pendingPauseVerifyByProject = new Map();
    const loadingProjectDetailIds = new Set();
    const catchUpRetrySeqByProject = new Map();
    const expandedComposerRooms = new Set();
    const draftMessages = new Map();
    const sendingMessageRooms = new Set();
    const messageErrorByRoom = new Map();
    const pendingMessageReqIds = new Map();
    const selectedProjectReviewByProject = new Map();
    const projectFeedOrderByProject = new Map();
    const roadmapFilterByProject = new Map();
    const roadmapExpandDoneByProject = new Map();
    const roadmapExpandWaitingByProject = new Map();
    const knownCompletedProjectIds = new Set();
    let authTokenDraft = "";
    let createFormOpen = false;
    let createFormMode = "project";
    const createDrafts = {
      project: { title: "", goal: "", goalSpec: "", stages: "", initialMessage: "" },
      room: { title: "", subtask: "", initialMessage: "" }
    };
    const pendingCreateAttemptByMode = { project: null, room: null };
    const creatingByMode = { project: false, room: false };
    const createErrorByMode = { project: "", room: "" };
    const createLinkTargetByMode = { project: "", room: "" };
    let telegramAdminState = null;
    let bindingTelegramKey = "";
    let telegramBindError = "";
    let lastTelegramPollMs = 0;
    const PRESERVED_FOCUS_IDS = new Set([
      "authTokenInput",
      "operatorMsgInput",
      "projectPauseReasonInput",
      "createProjTitleInput",
      "createProjGoalInput",
      "createProjGoalSpecInput",
      "createProjStagesInput",
      "createProjMsgInput",
      "createRoomTitleInput",
      "createRoomSubtaskInput",
      "createRoomMsgInput"
    ]);

    function makeClientRequestId() {
      return "ui-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
    }

    function slugifyHandle(name, fallback) {
      const collapsed = String(name || "").trim().split(/\\s+/).filter(Boolean).join("-");
      const cleaned = collapsed.replace(/[^A-Za-zА-Яа-яЁё0-9._-]/g, "");
      return cleaned || fallback;
    }

    const RESERVED_DEV_HANDLES = new Set(["reviewer", "ревьюер", "ревьюеру", "all", "both", "все", "оба", "обеим", "всем"]);
    const RESERVED_REV_HANDLES = new Set(["author", "developer", "автор", "автору", "all", "both", "все", "оба", "обеим", "всем"]);

    function hasCollidingClientNames(dev, rev) {
      if (!dev || !rev) return false;
      if (dev.toLowerCase() === rev.toLowerCase()) return true;
      const dSlug = slugifyHandle(dev, "").toLowerCase();
      const rSlug = slugifyHandle(rev, "").toLowerCase();
      return Boolean(dSlug && rSlug && dSlug === rSlug);
    }

    function getMentionOptions(room) {
      const dev = String((room && room.developer_client) || "").trim();
      const rev = String((room && room.reviewer_client) || "").trim();
      const colliding = hasCollidingClientNames(dev, rev);
      const rawDevSlug = slugifyHandle(dev, "");
      const rawRevSlug = slugifyHandle(rev, "");
      const devHandle = (colliding || !rawDevSlug || RESERVED_DEV_HANDLES.has(rawDevSlug.toLowerCase()))
        ? "author"
        : rawDevSlug;
      const revHandle = (colliding || !rev || !rawRevSlug || RESERVED_REV_HANDLES.has(rawRevSlug.toLowerCase()))
        ? "reviewer"
        : rawRevSlug;
      return [
        {
          handle: devHandle,
          role: "author",
          label: "@" + devHandle,
          desc: "Автор" + (dev ? (" · " + dev) : " · ждёт подключения"),
          pillClass: "role-dev",
          search: [devHandle, dev, "author", "developer", "автор", "автору"].join(" ").toLowerCase()
        },
        {
          handle: revHandle,
          role: "reviewer",
          label: "@" + revHandle,
          desc: "Ревьюер" + (rev ? (" · " + rev) : " · ждёт подключения"),
          pillClass: "role-rev",
          search: [revHandle, rev, "reviewer", "ревьюер", "ревьюеру"].join(" ").toLowerCase()
        },
        {
          handle: "all",
          role: "both",
          label: "@all",
          desc: "Обеим моделям",
          pillClass: "role-user-msg",
          search: "all both все оба обеим всем"
        }
      ];
    }

    function inferDraftTargetRole(room, text) {
      const re = /(?:^|\\s)@([A-Za-zА-Яа-яЁё0-9._-]+)/g;
      const tokens = [];
      let m;
      while ((m = re.exec(String(text || ""))) !== null) {
        tokens.push(m[1].toLowerCase());
      }
      if (tokens.length === 0) return "both";
      if (tokens.some((t) => ["all", "both", "все", "оба", "обеим", "всем"].includes(t))) {
        return "both";
      }
      const dev = String((room && room.developer_client) || "").trim();
      const rev = String((room && room.reviewer_client) || "").trim();
      const colliding = hasCollidingClientNames(dev, rev);
      const authorSet = new Set(["author", "developer", "автор", "автору"]);
      const reviewerSet = new Set(["reviewer", "ревьюер", "ревьюеру"]);
      if (!colliding) {
        const dLow = dev.toLowerCase();
        const dSlug = slugifyHandle(dev, "").toLowerCase();
        if (dLow && !RESERVED_DEV_HANDLES.has(dLow)) authorSet.add(dLow);
        if (dSlug && !RESERVED_DEV_HANDLES.has(dSlug)) authorSet.add(dSlug);
        const rLow = rev.toLowerCase();
        const rSlug = slugifyHandle(rev, "").toLowerCase();
        if (rLow && !RESERVED_REV_HANDLES.has(rLow)) reviewerSet.add(rLow);
        if (rSlug && !RESERVED_REV_HANDLES.has(rSlug)) reviewerSet.add(rSlug);
      }
      const hitAuthor = tokens.some((t) => authorSet.has(t));
      const hitRev = tokens.some((t) => reviewerSet.has(t));
      if (hitAuthor && !hitRev) return "author";
      if (hitRev && !hitAuthor) return "reviewer";
      return "both";
    }

    function findActiveMentionToken(text, cursorPos) {
      const pos = typeof cursorPos === "number" ? cursorPos : String(text || "").length;
      const before = String(text || "").slice(0, pos);
      const m = before.match(/(?:^|\\s)@([A-Za-zА-Яа-яЁё0-9._-]*)$/);
      if (!m) return null;
      const query = m[1];
      const atStart = pos - query.length - 1;
      return { query: query.toLowerCase(), start: atStart, end: pos };
    }

    function makeRoleBadgesNodes(room, opts) {
      const options = opts || {};
      const isClosedObj = Boolean(room.ball === "done" || room.status === "completed");
      const devName = room.developer_client || (isClosedObj ? "Автор" : "ждёт подключения");
      const revName = room.reviewer_client || (isClosedObj ? "Ревьюер" : "ждёт подключения");
      const ball = options.effectiveBall !== undefined ? options.effectiveBall : room.ball;
      const authorActive = Boolean(room.developer_client)
        && (ball === "developer" || ball === "operator_dev" || options.phase === "developing");
      const revActive = Boolean(room.reviewer_client)
        && (ball === "reviewer" || ball === "operator_rev");

      const aBadge = document.createElement("span");
      aBadge.className = "role-badge-pair is-author" + (authorActive ? " is-active-holder" : "");
      const effCliAuthor = options.cliAuthorConnected !== undefined
        ? Boolean(options.cliAuthorConnected)
        : Boolean(!isClosedObj && room && room.cli_author_connected);
      const effCliRev = options.cliReviewerConnected !== undefined
        ? Boolean(options.cliReviewerConnected)
        : Boolean(!isClosedObj && room && room.cli_reviewer_connected);

      const aKey = document.createElement("span");
      aKey.className = "role-badge-key";
      aKey.textContent = "Автор:";
      const aVal = document.createElement("span");
      aVal.className = "role-badge-val";
      aVal.textContent = devName;
      aBadge.append(aKey, aVal);
      if (effCliAuthor) {
        const aSse = document.createElement("span");
        aSse.className = "cli-sse-dot";
        aSse.textContent = "SSE";
        aBadge.appendChild(aSse);
      }

      const rBadge = document.createElement("span");
      rBadge.className = "role-badge-pair is-reviewer" + (revActive ? " is-active-holder" : "");
      const rKey = document.createElement("span");
      rKey.className = "role-badge-key";
      rKey.textContent = "Ревьюер:";
      const rVal = document.createElement("span");
      rVal.className = "role-badge-val";
      rVal.textContent = revName;
      rBadge.append(rKey, rVal);
      if (effCliRev) {
        const rSse = document.createElement("span");
        rSse.className = "cli-sse-dot";
        rSse.textContent = "SSE";
        rBadge.appendChild(rSse);
      }

      return [aBadge, rBadge];
    }

    function currentRouteRoomId() {
      const m = window.location.pathname.match(/^\\/r\\/([A-Za-z0-9._-]{2,64})\\/?$/);
      return m ? m[1] : null;
    }

    function currentRouteProjectId() {
      const m = window.location.pathname.match(/^\\/p\\/([A-Za-z0-9._-]{2,64})\\/?$/);
      return m ? m[1] : null;
    }

    function currentOverviewScreen() {
      return /^\\/sessions\\/?$/.test(String(window.location.pathname || "")) ? "sessions" : "projects";
    }

    function formatProjectHeading(proj) {
      if (!proj) return "";
      const base = String(proj.title || "").trim();
      const ar = proj.active_room;
      const stage = String((ar && ar.subtask) || proj.current_stage || "").trim();
      return stage ? (base + " · " + stage) : base;
    }

    function populateProjectHeadingNode(el, proj, withPill) {
      if (withPill) {
        const pill = document.createElement("span");
        pill.className = "proj-kind-pill";
        pill.textContent = "Проект";
        el.appendChild(pill);
      }
      const base = String(proj.title || "").trim();
      const ar = proj.active_room;
      const stage = String((ar && ar.subtask) || proj.current_stage || "").trim();
      const baseSpan = document.createElement("span");
      baseSpan.textContent = base;
      el.appendChild(baseSpan);
      if (stage) {
        const sepSpan = document.createElement("span");
        sepSpan.className = "subtask-sep";
        sepSpan.textContent = " · ";
        const subSpan = document.createElement("span");
        subSpan.className = "subtask-part";
        subSpan.textContent = stage;
        el.append(sepSpan, subSpan);
      }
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
      const routeProjId = currentRouteProjectId();
      if (routeProjId) {
        const proj = mergeProjectForDetailView(routeProjId);
        if (proj) {
          document.title = formatProjectHeading(proj) + " — Cross-Review";
          return;
        }
      }
      const routeId = currentRouteRoomId();
      if (routeId) {
        const room = mergeRoomForDetailView(routeId);
        if (room) {
          document.title = formatChatHeading(room) + " — Cross-Review";
          return;
        }
      }
      const activeProj = projects.find((p) => p.status !== "completed");
      if (currentOverviewScreen() === "sessions") {
        const activeWithSub = rooms.find((r) => !r.project_id && r.ball !== "done" && String(r.subtask || "").trim());
        if (activeWithSub) {
          document.title = formatChatHeading(activeWithSub) + " — Cross-Review";
          return;
        }
        document.title = "Разовые сессии — Cross-Review";
        return;
      }
      if (activeProj) {
        document.title = formatProjectHeading(activeProj) + " — Cross-Review";
        return;
      }
      document.title = "Проекты — Cross-Review";
    }

    function applyRouteChange(roomId, projectId) {
      activeRoomMissing = false;
      historyLoadError = "";
      activeProjectMissing = false;
      projectLoadError = "";
      if (!roomId || !activeRoomDetail || activeRoomDetail.room_id !== roomId) {
        activeRoomDetail = null;
      }
      if (!projectId || !activeProjectDetail || activeProjectDetail.project_id !== projectId) {
        activeProjectDetail = null;
      }
      render();
      if (projectId) {
        loadProjectDetail(projectId);
      } else if (roomId) {
        loadRoomDetail(roomId);
      }
    }

    function navigateToScreen(screen) {
      const nextScreen = screen === "sessions" ? "sessions" : "projects";
      const targetPath = nextScreen === "sessions" ? "/sessions" : "/";
      if (createFormOpen) {
        createFormMode = nextScreen === "sessions" ? "room" : "project";
      }
      const alreadyOnTargetOverview = (
        !currentRouteRoomId()
        && !currentRouteProjectId()
        && currentOverviewScreen() === nextScreen
      );
      if (!alreadyOnTargetOverview && window.location.pathname !== targetPath) {
        window.history.pushState({ overviewScreen: nextScreen }, "", targetPath);
      }
      applyRouteChange(null, null);
    }

    function navigateTo(roomId) {
      if (!roomId) {
        navigateToScreen("projects");
        return;
      }
      const targetPath = "/r/" + encodeURIComponent(roomId);
      if (window.location.pathname !== targetPath) {
        window.history.pushState(null, "", targetPath);
      }
      applyRouteChange(roomId, null);
    }

    function navigateToProject(projectId, explicitReviewRoomId) {
      const chosenRoomId = explicitReviewRoomId || null;
      if (projectId) {
        if (chosenRoomId) {
          selectedProjectReviewByProject.set(projectId, chosenRoomId);
        } else {
          selectedProjectReviewByProject.delete(projectId);
        }
      }
      const targetPath = projectId ? ("/p/" + encodeURIComponent(projectId)) : "/";
      const navState = projectId ? { selectedReviewRoomId: chosenRoomId } : null;
      if (window.location.pathname !== targetPath) {
        window.history.pushState(navState, "", targetPath);
      } else if (projectId && window.history && typeof window.history.replaceState === "function") {
        window.history.replaceState(navState, "", targetPath);
      }
      applyRouteChange(null, projectId);
    }

    window.addEventListener("popstate", (ev) => {
      const projId = currentRouteProjectId();
      const roomId = currentRouteRoomId();
      if (projId) {
        const st = (ev && ev.state !== undefined) ? ev.state : (window.history && window.history.state);
        if (st && st.selectedReviewRoomId) {
          selectedProjectReviewByProject.set(projId, st.selectedReviewRoomId);
        } else {
          selectedProjectReviewByProject.delete(projId);
        }
      } else if (!roomId && createFormOpen) {
        createFormMode = currentOverviewScreen() === "sessions" ? "room" : "project";
      }
      applyRouteChange(roomId, projId);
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

    function copyTextToClipboard(text, onDone, onFail) {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        navigator.clipboard.writeText(text).then(
          () => { if (typeof onDone === "function") onDone(); },
          () => fallbackCopy(text, onDone, onFail)
        );
      } else {
        fallbackCopy(text, onDone, onFail);
      }
    }

    function fallbackCopy(text, onDone, onFail) {
      if (!document.body || typeof document.execCommand !== "function") {
        if (typeof onFail === "function") onFail();
        return;
      }
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      let copiedOk = false;
      try {
        copiedOk = document.execCommand("copy") === true;
      } catch (e) {
        copiedOk = false;
      }
      document.body.removeChild(ta);
      if (copiedOk) {
        if (typeof onDone === "function") onDone();
      } else if (typeof onFail === "function") {
        onFail();
      }
    }

    function roomHasUnclosedFindings(room) {
      if (!room) return false;
      const fs = room.findings_summary;
      if (fs && (
        Number(fs.unresolved_blocking || 0) > 0
        || Number(fs.open_non_blocking || 0) > 0
        || Number(fs.addressed_non_blocking || 0) > 0
      )) {
        return true;
      }
      const list = Array.isArray(room.findings) ? room.findings : [];
      return list.some((f) => f && (f.status === "open" || f.status === "addressed"));
    }

    function isReviewerApprovedDone(room) {
      if (!room || room.ball !== "done") return false;
      const turns = Array.isArray(room.turns) && room.turns.length > 0 ? room.turns : null;
      const t = room.latest_turn || (turns ? turns[turns.length - 1] : null);
      return Boolean(t && t.actor === "reviewer" && t.action === "done");
    }

    function resolveWorkState(room) {
      if (room.work_state) return room.work_state;
      if (room.ball === "done") return "done";
      if (room.ball === "operator_dev" || room.ball === "operator_rev") return "paused";
      if (Number(room.turn_count || 0) === 0 && room.ball === "developer" && room.developer_client) {
        return "in_progress";
      }
      return "handed_off";
    }

    function setObjectClientReceivedSec(obj, clientSec) {
      if (!obj || typeof obj !== "object") return obj;
      Object.defineProperty(obj, "_clientReceivedSec", {
        value: typeof clientSec === "number" ? clientSec : (Date.now() / 1000),
        enumerable: false,
        configurable: true,
        writable: true
      });
      return obj;
    }

    function copyOrStampServerTime(target, freshSource, prevSource) {
      if (!target || typeof target !== "object") return target;
      const nowSec = Date.now() / 1000;
      if (freshSource && typeof freshSource.server_now === "number" && freshSource.server_now > 0) {
        target.server_now = freshSource.server_now;
        setObjectClientReceivedSec(
          target,
          typeof freshSource._clientReceivedSec === "number" ? freshSource._clientReceivedSec : nowSec
        );
      } else if (prevSource && typeof prevSource.server_now === "number" && prevSource.server_now > 0) {
        target.server_now = prevSource.server_now;
        setObjectClientReceivedSec(
          target,
          typeof prevSource._clientReceivedSec === "number" ? prevSource._clientReceivedSec : nowSec
        );
      } else if (typeof target.server_now === "number" && target.server_now > 0) {
        setObjectClientReceivedSec(
          target,
          typeof target._clientReceivedSec === "number" ? target._clientReceivedSec : nowSec
        );
      }
      return target;
    }

    function effectiveServerNowForObj(obj) {
      if (!obj || typeof obj.server_now !== "number" || !(obj.server_now > 0)) {
        return null;
      }
      if (typeof obj._clientReceivedSec !== "number") {
        setObjectClientReceivedSec(obj, Date.now() / 1000);
      }
      return obj.server_now + Math.max(0, Date.now() / 1000 - obj._clientReceivedSec);
    }

    const VALID_PROJECT_DEV_STATES = new Set(["working", "waiting_pickup", "waiting_external"]);
    function resolveEffectiveProjectDevState(proj) {
      if (!proj) return "waiting_pickup";
      if (VALID_PROJECT_DEV_STATES.has(proj.dev_work_state)) return proj.dev_work_state;
      if (!proj.developer_client) return "waiting_pickup";
      return (projectHasPlan(proj) && Number(proj.review_count || 0) > 0) ? "working" : "waiting_pickup";
    }

    function resolveRoomActivityState(room) {
      if (!room) return "waiting_pickup";
      if (room.ball === "done") return "completed";
      const srvNow = effectiveServerNowForObj(room);
      const stallSec = typeof room.stall_threshold_sec === "number" ? room.stall_threshold_sec : 0;
      const pickupSec = typeof room.pickup_timeout_sec === "number" ? room.pickup_timeout_sec : 0;
      const effPickupLimit = pickupSec > 0 ? pickupSec : stallSec;

      if (room.ball === "operator_dev" || room.ball === "operator_rev") {
        if (!room.operator_answered) return "waiting_operator";
        if (srvNow !== null && effPickupLimit > 0) {
          const ansAnchor = Number(room.operator_answer_at || room.ball_updated_at || room.updated_at || srvNow);
          if (Math.max(0, srvNow - ansAnchor) >= effPickupLimit) return "stalled";
        } else if (room.activity_state === "stalled") {
          return "stalled";
        }
        return "waiting_operator_pickup";
      }

      if (room.opponent_timed_out) return "stalled";
      const ws = resolveWorkState(room);
      if (ws === "in_progress") {
        if (srvNow !== null && stallSec > 0) {
          const workAnchor = Number(room.ball_activity_at || room.ball_claimed_at || room.ball_updated_at || room.updated_at || srvNow);
          if (Math.max(0, srvNow - workAnchor) >= stallSec) return "stalled";
        } else if (room.activity_state === "stalled") {
          return "stalled";
        }
        return "working";
      }

      if (srvNow !== null && effPickupLimit > 0) {
        const handAnchor = Number(room.ball_updated_at || room.updated_at || srvNow);
        if (Math.max(0, srvNow - handAnchor) >= effPickupLimit) return "stalled";
      } else if (room.activity_state === "stalled") {
        return "stalled";
      }
      return "waiting_pickup";
    }

    function resolveProjectActivityState(proj) {
      if (!proj) return "waiting_pickup";
      if (proj.status === "completed" || proj.phase === "completed") return "completed";
      const ar = proj.active_room;
      if (ar && ar.ball !== "done") {
        return resolveRoomActivityState(ar);
      }
      if (proj.phase === "paused" || proj.operator_paused) return "paused";

      const srvNow = effectiveServerNowForObj(proj);
      const stallSec = typeof proj.stall_threshold_sec === "number" ? proj.stall_threshold_sec : 0;
      const pickupSec = typeof proj.pickup_timeout_sec === "number" ? proj.pickup_timeout_sec : 0;
      const effPickupLimit = pickupSec > 0 ? pickupSec : stallSec;
      const devWs = resolveEffectiveProjectDevState(proj);

      if (devWs === "waiting_external") {
        if (proj.external_wait_answered) {
          if (srvNow !== null && effPickupLimit > 0) {
            const extAnchor = Number(
              proj.external_wait_answer_at || proj.dev_state_updated_at || proj.last_activity_at || proj.updated_at || srvNow
            );
            if (Math.max(0, srvNow - extAnchor) >= effPickupLimit) return "stalled";
          } else if (proj.activity_state === "stalled") {
            return "stalled";
          }
          return "waiting_pickup";
        }
        return "listening_idle";
      }

      if (devWs === "waiting_pickup") {
        if (srvNow !== null && effPickupLimit > 0) {
          const pickAnchor = Number(proj.dev_state_updated_at || proj.last_activity_at || proj.updated_at || srvNow);
          if (Math.max(0, srvNow - pickAnchor) >= effPickupLimit) return "stalled";
        } else if (proj.activity_state === "stalled") {
          return "stalled";
        }
        return "waiting_pickup";
      }

      if (srvNow !== null && stallSec > 0) {
        const devAnchor = Number(
          proj.last_model_activity_at || proj.dev_state_updated_at || proj.last_activity_at || proj.updated_at || srvNow
        );
        if (Math.max(0, srvNow - devAnchor) >= stallSec) return "stalled";
      } else if (proj.activity_state === "stalled") {
        return "stalled";
      }
      return "working";
    }

    function describeBall(room) {
      const dev = room.developer_client || "Автор";
      const rev = room.reviewer_client || "Ревьюер";
      const ws = resolveWorkState(room);
      const turnsCount = Number(room.turn_count || 0);
      const turnSuffix = turnsCount > 0 ? (" · ход № " + turnsCount) : "";

      if (room.opponent_timed_out && (room.ball === "reviewer" || room.ball === "developer")) {
        const silentWho = room.ball === "reviewer" ? rev : dev;
        if (room.timeout_kind === "pickup_timeout") {
          return {
            tone: "tone-op",
            hollowDot: false,
            since: room.ball_activity_at || room.ball_updated_at || room.updated_at,
            badge: "Не подхвачено · ждёт " + silentWho,
            bannerTitle: "Задание ещё не взято в работу · нет progress от " + silentWho + turnSuffix,
            hint: "Открой чат " + silentWho + ": ревью ещё не подтверждено через progress."
          };
        }
        return {
          tone: "tone-op",
          hollowDot: false,
          since: room.ball_activity_at || room.ball_claimed_at || room.ball_updated_at || room.updated_at,
          badge: "Тайм-аут · нет ответа от " + silentWho,
          bannerTitle: "Тайм-аут ожидания · нет ответа от " + silentWho + turnSuffix,
          hint: "Проверь чат " + silentWho + ": возможно, закончились токены или сессия перезагрузилась."
        };
      }

      if (room.ball === "reviewer") {
        const actSt = resolveRoomActivityState(room);
        if (ws === "in_progress") {
          if (actSt === "stalled") {
            return {
              tone: "tone-op",
              hollowDot: false,
              since: room.ball_activity_at || room.ball_claimed_at || room.ball_updated_at || room.updated_at,
              badge: "Замерло · нет движения от " + rev,
              bannerTitle: "Замерло · давно нет progress от " + rev + turnSuffix,
              hint: "Проверь чат " + rev + ": ход взят в работу, но обновление progress давно не поступало."
            };
          }
          return {
            tone: "tone-rev",
            hollowDot: false,
            since: room.ball_claimed_at || room.ball_updated_at || room.updated_at,
            badge: "В работе · " + rev,
            bannerTitle: "В работе · " + rev + turnSuffix,
            hint: ""
          };
        }
        if (actSt === "stalled") {
          return {
            tone: "tone-op",
            hollowDot: false,
            since: room.ball_updated_at || room.updated_at,
            badge: "Не подхвачено · ждёт " + rev,
            bannerTitle: "Задание ещё не взято в работу · нет progress от " + rev + turnSuffix,
            hint: "Открой чат " + rev + ": ревью ещё не подтверждено через progress."
          };
        }
        return {
          tone: "tone-wait",
          hollowDot: true,
          since: room.ball_updated_at || room.updated_at,
          badge: room.reviewer_client
            ? ("Передано · ожидает " + rev)
            : "Передано · ждёт подключения по ссылке",
          bannerTitle: room.reviewer_client
            ? ("Передано · ожидает " + rev + turnSuffix)
            : ("Передано · ждёт подключения по ссылке" + turnSuffix),
          hint: room.reviewer_client
            ? ""
            : (room.project_id
              ? ("Передай постоянную ссылку проекта /p/" + room.project_id + " во второй чат — он подключится к текущему и следующим ревью проекта.")
              : "Передай ссылку этой страницы во второй чат — он подключится и заберёт ход в работу.")
        };
      }
      if (room.ball === "operator_dev") {
        const opActD = resolveRoomActivityState(room);
        if (room.operator_answered) {
          return {
            tone: opActD === "stalled" ? "tone-op" : "tone-wait",
            hollowDot: opActD !== "stalled",
            since: room.operator_answer_at || room.ball_updated_at || room.updated_at,
            badge: opActD === "stalled"
              ? ("Замерло после ответа · ждёт " + dev)
              : ("Ответ дан · ждём подхвата " + dev),
            bannerTitle: (opActD === "stalled"
              ? ("Замерло после ответа оператора · нет продолжения от " + dev)
              : ("Ответ оператора записан · ждём продолжения " + dev)) + turnSuffix,
            hint: opActD === "stalled"
              ? ("Ответ уже в сообщениях оператора, но " + dev + " не возобновил ход — проверь чат " + dev + ".")
              : ("Ответ записан в сообщениях оператора — слушатель " + dev + " продолжит ход.")
          };
        }
        return {
          tone: "tone-op",
          hollowDot: false,
          since: room.ball_updated_at || room.updated_at,
          badge: "Ждёт тебя в чате " + dev,
          bannerTitle: "Ждёт тебя в чате " + dev + turnSuffix,
          hint: "Пауза без зацикливания. Ответь реплаем в Telegram, сообщением справа или в открытом чате " + dev + "."
        };
      }
      if (room.ball === "operator_rev") {
        const opActR = resolveRoomActivityState(room);
        if (room.operator_answered) {
          return {
            tone: opActR === "stalled" ? "tone-op" : "tone-wait",
            hollowDot: opActR !== "stalled",
            since: room.operator_answer_at || room.ball_updated_at || room.updated_at,
            badge: opActR === "stalled"
              ? ("Замерло после ответа · ждёт " + rev)
              : ("Ответ дан · ждём подхвата " + rev),
            bannerTitle: (opActR === "stalled"
              ? ("Замерло после ответа оператора · нет продолжения от " + rev)
              : ("Ответ оператора записан · ждём продолжения " + rev)) + turnSuffix,
            hint: opActR === "stalled"
              ? ("Ответ уже в сообщениях оператора, но " + rev + " не возобновил ход — проверь чат " + rev + ".")
              : ("Ответ записан в сообщениях оператора — слушатель " + rev + " продолжит ход.")
          };
        }
        return {
          tone: "tone-op",
          hollowDot: false,
          since: room.ball_updated_at || room.updated_at,
          badge: "Ждёт тебя в чате " + rev,
          bannerTitle: "Ждёт тебя в чате " + rev + turnSuffix,
          hint: "Пауза без зацикливания. Ответь реплаем в Telegram, сообщением справа или в открытом чате " + rev + "."
        };
      }
      if (room.ball === "done") {
        if (isReviewerApprovedDone(room)) {
          const hasOpenNotes = roomHasUnclosedFindings(room);
          return {
            tone: "tone-done",
            hollowDot: false,
            since: room.ball_updated_at || room.updated_at,
            badge: hasOpenNotes ? "Одобрено · открытых блокеров нет" : "Завершено · замечаний нет",
            bannerTitle: hasOpenNotes ? "Завершено · открытых блокеров нет" : "Завершено · замечаний нет",
            hint: ""
          };
        }
        const lt = room && room.latest_turn;
        if (lt && lt.action === "done" && lt.actor === "developer") {
          return {
            tone: "tone-op",
            hollowDot: false,
            since: room.ball_updated_at || room.updated_at,
            badge: "Закрыто автором без подтверждения ревьюера",
            bannerTitle: "Закрыто автором без подтверждения ревьюера",
            hint: "Автор закрыл комнату самостоятельно без итогового подтверждения ревьюера."
          };
        }
        return {
          tone: "tone-wait",
          hollowDot: false,
          since: room.ball_updated_at || room.updated_at,
          badge: "Комната закрыта",
          bannerTitle: "Комната закрыта",
          hint: ""
        };
      }
      const devActSt = resolveRoomActivityState(room);
      if (ws === "in_progress") {
        if (devActSt === "stalled") {
          return {
            tone: "tone-op",
            hollowDot: false,
            since: room.ball_activity_at || room.ball_claimed_at || room.ball_updated_at || room.updated_at,
            badge: "Замерло · нет движения от " + dev,
            bannerTitle: "Замерло · давно нет progress от " + dev + turnSuffix,
            hint: "Проверь чат " + dev + ": ход взят в работу, но обновление progress давно не поступало."
          };
        }
        return {
          tone: "tone-dev",
          hollowDot: false,
          since: room.ball_claimed_at || room.ball_updated_at || room.updated_at,
          badge: "В работе · " + dev,
          bannerTitle: "В работе · " + dev + turnSuffix,
          hint: ""
        };
      }
      if (!room.developer_client && turnsCount === 0) {
        return {
          tone: "tone-wait",
          hollowDot: true,
          since: room.ball_updated_at || room.updated_at,
          badge: "Ждёт подключения автора",
          bannerTitle: "Сессия создана · ждёт подключения автора",
          hint: room.project_id
            ? ("Скопируй запросы ниже с постоянной ссылкой /p/" + room.project_id + " в чаты автора и ревьюера.")
            : "Скопируй запросы ниже в чаты автора и ревьюера — автор подключится и отправит первый ход."
        };
      }
      if (devActSt === "stalled") {
        return {
          tone: "tone-op",
          hollowDot: false,
          since: room.ball_updated_at || room.updated_at,
          badge: "Не подхвачено · ждёт " + dev,
          bannerTitle: "Задание ещё не взято в работу · нет progress от " + dev + turnSuffix,
          hint: "Открой чат " + dev + ": ход ещё не подтверждён через progress."
        };
      }
      return {
        tone: "tone-wait",
        hollowDot: true,
        since: room.ball_updated_at || room.updated_at,
        badge: "Передано · ожидает " + dev,
        bannerTitle: "Передано · ожидает " + dev + turnSuffix,
        hint: ""
      };
    }

    function describeOverviewSummary(room) {
      const t = room.latest_turn;
      if (!t) {
        if (!room.developer_client) {
          return {
            leftLabel: "Старт сессии",
            leftText: "Сессия создана в веб-панели и ждёт подключения моделей. Открой карточку, чтобы скопировать запросы для автора и ревьюера.",
            rightLabel: "",
            rightText: ""
          };
        }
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
          const hasOpenNotesTurn = roomHasUnclosedFindings(room);
          return {
            cardClass: "turn-done",
            pillClass: "role-done",
            arrow: t.client_name + " → Завершение",
            badge: hasOpenNotesTurn ? "Ревью одобрено · открытых блокеров нет" : "Ревью закрыто без замечаний",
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

    function hasStructuredRoadmap(proj) {
      if (!proj) return false;
      if (proj.roadmap_summary && proj.roadmap_summary.has_roadmap === true) return true;
      return Array.isArray(proj.outcomes) && proj.outcomes.length > 0
        && Array.isArray(proj.steps) && proj.steps.length > 0;
    }

    function projectHasPlan(proj) {
      if (!proj) return false;
      if (hasStructuredRoadmap(proj)) return true;
      return (proj.done_items || []).length > 0
        || (proj.remaining_items || []).length > 0
        || (proj.deferred_items || []).length > 0;
    }

    function padStepNum(idx) {
      const n = Number(idx || 0);
      return n < 10 ? ("0" + n) : String(n);
    }

    function formatStepIndexSpan(stepObjs) {
      if (!Array.isArray(stepObjs) || stepObjs.length === 0) return "";
      const runs = [];
      let runStart = Number(stepObjs[0].index || 1);
      let runEnd = runStart;
      for (let i = 1; i < stepObjs.length; i += 1) {
        const cur = Number(stepObjs[i].index || (i + 1));
        if (cur === runEnd + 1) {
          runEnd = cur;
        } else {
          runs.push([runStart, runEnd]);
          runStart = cur;
          runEnd = cur;
        }
      }
      runs.push([runStart, runEnd]);
      const fmtRun = (pair) => (
        pair[0] === pair[1]
          ? ("#" + padStepNum(pair[0]))
          : ("#" + padStepNum(pair[0]) + "–#" + padStepNum(pair[1]))
      );
      if (runs.length <= 3) {
        return runs.map(fmtRun).join(", ");
      }
      return fmtRun(runs[0]) + ", " + fmtRun(runs[1]) + ", …, #" + padStepNum(runs[runs.length - 1][1]);
    }

    function normalizeProjectRoadmapView(proj) {
      const rawOutcomes = Array.isArray(proj && proj.outcomes) ? proj.outcomes : [];
      const rawSteps = Array.isArray(proj && proj.steps) ? proj.steps : [];
      const rawArts = Array.isArray(proj && proj.artifacts) ? proj.artifacts : [];
      const artByKey = new Map();
      rawArts.forEach((a) => {
        if (a && a.key) artByKey.set(String(a.key), a);
      });
      const producerByArt = new Map();
      rawSteps.forEach((s) => {
        (s.produces_artifacts || []).forEach((ak) => {
          if (ak) producerByArt.set(String(ak), String(s.key));
        });
      });
      const rawStepByKey = new Map();
      rawSteps.forEach((s) => {
        if (s && s.key) rawStepByKey.set(String(s.key), s);
      });
      const dependentsByKey = new Map();
      rawSteps.forEach((s) => {
        if (s && s.key) dependentsByKey.set(String(s.key), []);
      });
      rawSteps.forEach((s) => {
        if (!s || !s.key) return;
        (s.depends_on || []).forEach((dk) => {
          if (dependentsByKey.has(String(dk))) {
            dependentsByKey.get(String(dk)).push(String(s.key));
          }
        });
      });

      const steps = rawSteps.map((s, idx) => {
        const key = String(s.key || ("s" + (idx + 1)));
        const st = String(s.status || "planned");
        const detail = String(s.detail || "detailed");
        const deps = Array.isArray(s.depends_on) ? s.depends_on.map(String) : [];
        const reqArts = Array.isArray(s.requires_artifacts) ? s.requires_artifacts.map(String) : [];
        const prodArts = Array.isArray(s.produces_artifacts) ? s.produces_artifacts.map(String) : [];
        const unmetSteps = Array.isArray(s.unmet_step_keys)
          ? s.unmet_step_keys.map(String)
          : deps.filter((dk) => {
              const dep = rawStepByKey.get(dk);
              return !dep || dep.status !== "done";
            });
        const defBlockers = Array.isArray(s.deferred_blocker_keys)
          ? s.deferred_blocker_keys.map(String)
          : deps.filter((dk) => {
              const dep = rawStepByKey.get(dk);
              return Boolean(dep && dep.status === "deferred");
            });
        const unmetArts = Array.isArray(s.unmet_artifact_keys)
          ? s.unmet_artifact_keys.map(String)
          : reqArts.filter((ak) => {
              const a = artByKey.get(ak);
              return !a || (a.status !== "ready" && a.status !== "verified");
            });
        const extArts = Array.isArray(s.external_artifact_keys)
          ? s.external_artifact_keys.map(String)
          : reqArts.filter((ak) => !producerByArt.has(ak));
        const unlocks = Array.isArray(s.unlocks_step_keys)
          ? s.unlocks_step_keys.map(String)
          : (dependentsByKey.get(key) || []);

        let eff = s.effective_status ? String(s.effective_status) : st;
        if (!s.effective_status && st === "planned") {
          if (unmetSteps.length > 0 || unmetArts.length > 0) eff = "blocked";
          else if (detail === "sketch") eff = "sketch";
          else eff = "ready";
        }
        return {
          key: key,
          index: Number(s.index || (idx + 1)),
          outcome_key: String(s.outcome_key || ""),
          title: String(s.title || key),
          status: st,
          effective_status: eff,
          detail: detail,
          track: String(s.track || ""),
          value: String(s.value || ""),
          check: String(s.check || ""),
          evidence: String(s.evidence || ""),
          defer_reason: String(s.defer_reason || ""),
          depends_on: deps,
          requires_artifacts: reqArts,
          produces_artifacts: prodArts,
          unmet_step_keys: unmetSteps,
          deferred_blocker_keys: defBlockers,
          unmet_artifact_keys: unmetArts,
          external_artifact_keys: extArts,
          unlocks_step_keys: unlocks
        };
      });

      const outcomes = rawOutcomes.map((o, idx) => {
        const key = String(o.key || ("o" + (idx + 1)));
        const artKeys = Array.isArray(o.artifact_keys) ? o.artifact_keys.map(String) : [];
        const oSteps = steps.filter((s) => s.outcome_key === key);
        const activeS = oSteps.filter((s) => s.status !== "deferred");
        const doneCnt = o.done_steps !== undefined ? Number(o.done_steps) : activeS.filter((s) => s.status === "done").length;
        const activeCnt = o.active_steps !== undefined ? Number(o.active_steps) : activeS.length;
        const inProgCnt = o.in_progress_steps !== undefined ? Number(o.in_progress_steps) : activeS.filter((s) => s.effective_status === "in_progress").length;
        const readyCnt = o.ready_steps !== undefined ? Number(o.ready_steps) : activeS.filter((s) => s.effective_status === "ready").length;
        const blockedCnt = o.blocked_steps !== undefined ? Number(o.blocked_steps) : activeS.filter((s) => s.effective_status === "blocked").length;
        const sketchReadyCnt = o.sketch_steps !== undefined ? Number(o.sketch_steps) : activeS.filter((s) => s.effective_status === "sketch").length;
        const sketchTotCnt = o.sketch_total_steps !== undefined ? Number(o.sketch_total_steps) : activeS.filter((s) => s.detail === "sketch").length;
        const defCnt = o.deferred_steps !== undefined ? Number(o.deferred_steps) : (oSteps.length - activeS.length);
        const unreadyArts = Array.isArray(o.unready_artifact_keys)
          ? o.unready_artifact_keys.map(String)
          : artKeys.filter((ak) => {
              const a = artByKey.get(ak);
              return !a || (a.status !== "ready" && a.status !== "verified");
            });
        const pct = o.progress_pct !== undefined
          ? Number(o.progress_pct)
          : (activeCnt > 0 ? Math.round((doneCnt / activeCnt) * 100) : 0);
        let status = o.status ? String(o.status) : "blocked";
        if (!o.status) {
          if (activeCnt === 0) status = "deferred";
          else if (doneCnt === activeCnt) status = unreadyArts.length === 0 ? "done" : "awaiting_artifact";
          else if (inProgCnt > 0 || doneCnt > 0) status = "in_progress";
          else if (readyCnt > 0) status = "ready";
          else if (sketchTotCnt === activeCnt) status = "sketch";
        }
        return {
          key: key,
          index: Number(o.index || (idx + 1)),
          title: String(o.title || key),
          result: String(o.result || ""),
          check: String(o.check || ""),
          artifact_keys: artKeys,
          status: status,
          progress_pct: pct,
          total_steps: o.total_steps !== undefined ? Number(o.total_steps) : oSteps.length,
          active_steps: activeCnt,
          done_steps: doneCnt,
          in_progress_steps: inProgCnt,
          ready_steps: readyCnt,
          blocked_steps: blockedCnt,
          sketch_steps: sketchReadyCnt,
          sketch_total_steps: sketchTotCnt,
          deferred_steps: defCnt,
          unready_artifact_keys: unreadyArts
        };
      });

      const srvSum = (proj && proj.roadmap_summary) || {};
      const stepsDone = srvSum.steps_done !== undefined ? Number(srvSum.steps_done) : steps.filter((s) => s.status === "done").length;
      const stepsDef = srvSum.steps_deferred !== undefined ? Number(srvSum.steps_deferred) : steps.filter((s) => s.status === "deferred").length;
      const activeTotal = Math.max(0, steps.length - stepsDef);
      const summary = {
        has_roadmap: outcomes.length > 0 && steps.length > 0,
        outcomes_total: srvSum.outcomes_total !== undefined ? Number(srvSum.outcomes_total) : outcomes.length,
        outcomes_done: srvSum.outcomes_done !== undefined ? Number(srvSum.outcomes_done) : outcomes.filter((o) => o.status === "done").length,
        steps_total: srvSum.steps_total !== undefined ? Number(srvSum.steps_total) : steps.length,
        steps_done: stepsDone,
        steps_in_progress: srvSum.steps_in_progress !== undefined ? Number(srvSum.steps_in_progress) : steps.filter((s) => s.effective_status === "in_progress").length,
        steps_ready: srvSum.steps_ready !== undefined ? Number(srvSum.steps_ready) : steps.filter((s) => s.effective_status === "ready").length,
        steps_blocked: srvSum.steps_blocked !== undefined ? Number(srvSum.steps_blocked) : steps.filter((s) => s.effective_status === "blocked").length,
        steps_sketch: srvSum.steps_sketch !== undefined ? Number(srvSum.steps_sketch) : steps.filter((s) => s.effective_status === "sketch").length,
        steps_deferred: stepsDef,
        progress_pct: srvSum.progress_pct !== undefined
          ? Number(srvSum.progress_pct)
          : (activeTotal > 0 ? Math.round((stepsDone / activeTotal) * 100) : 0)
      };

      return { outcomes: outcomes, steps: steps, summary: summary, artByKey: artByKey };
    }

    function describeProjectStatus(proj) {
      const dev = proj.developer_client || "Автор";
      const rev = proj.reviewer_client || "";
      const revCount = Number(proj.review_count || 0);
      if (proj.status === "completed" || proj.phase === "completed") {
        if (proj.completed_by === "reviewer" || proj.approved_by_reviewer === true) {
          return {
            tone: "tone-done",
            hollowDot: false,
            since: proj.completed_at || proj.updated_at,
            badge: "Проект завершён · одобрено ревьюером",
            bannerTitle: "Проект завершён · одобрено ревьюером",
            hint: proj.completion_summary || ""
          };
        }
        if (proj.completed_by === "developer") {
          return {
            tone: "tone-op",
            hollowDot: false,
            since: proj.completed_at || proj.updated_at,
            badge: "Проект закрыт автором без финального одобрения ревьюера",
            bannerTitle: "Проект закрыт автором без финального одобрения ревьюера",
            hint: proj.completion_summary || "Автор закрыл проект между ревью без финального подтверждения ревьюера."
          };
        }
        return {
          tone: "tone-wait",
          hollowDot: false,
          since: proj.completed_at || proj.updated_at,
          badge: "Проект завершён",
          bannerTitle: "Проект завершён",
          hint: proj.completion_summary || ""
        };
      }

      const ar = proj.active_room;
      if (ar && ar.ball !== "done") {
        const base = describeBall(ar);
        const rNum = Number(ar.review_number || revCount || 1);
        const revPrefix = "Ревью № " + rNum + (ar.is_final_review ? " (финальное)" : "") + " · ";
        if (proj.operator_paused) {
          const reasonNote = proj.pause_reason ? (" («" + proj.pause_reason + "»)") : "";
          const pauseHint = "Пауза запрошена" + reasonNote
            + ": открытое ревью дойдёт до контрольной точки (done), после чего проект встанет на паузу.";
          return {
            tone: base.tone,
            hollowDot: base.hollowDot,
            since: base.since,
            badge: revPrefix + base.badge + " · пауза после ревью",
            bannerTitle: revPrefix + (base.bannerTitle || base.badge) + " · пауза у контрольной точки",
            hint: base.hint ? (base.hint + " " + pauseHint) : pauseHint
          };
        }
        return {
          tone: base.tone,
          hollowDot: base.hollowDot,
          since: base.since,
          badge: revPrefix + base.badge,
          bannerTitle: revPrefix + (base.bannerTitle || base.badge),
          hint: base.hint
        };
      }

      if (proj.phase === "paused" || proj.operator_paused) {
        const afterPauseLbl = revCount > 0 ? (" · после ревью № " + revCount) : "";
        const reasonPart = proj.pause_reason ? ("Причина: «" + proj.pause_reason + "». ") : "";
        return {
          tone: "tone-paused",
          hollowDot: true,
          since: proj.paused_at || proj.updated_at,
          badge: "На паузе у контрольной точки" + afterPauseLbl,
          bannerTitle: "Проект на паузе у контрольной точки" + afterPauseLbl,
          hint: reasonPart + "Открытие следующего ревью и закрытие проекта приостановлены — нажми «Продолжить проект», чтобы модели двинулись дальше."
        };
      }

      const hasEmptyPlan = !projectHasPlan(proj);
      const projActSt = resolveProjectActivityState(proj);
      const devWs = resolveEffectiveProjectDevState(proj);
      const sinceDev = proj.last_activity_at || proj.dev_state_updated_at || proj.updated_at;
      const afterLabel = revCount > 0 ? (" · после ревью № " + revCount) : "";

      if (devWs === "waiting_external") {
        if (proj.external_wait_answered) {
          return {
            tone: projActSt === "stalled" ? "tone-op" : "tone-wait",
            hollowDot: projActSt !== "stalled",
            since: proj.external_wait_answer_at || sinceDev,
            badge: (projActSt === "stalled" ? "Замерло после ответа · ждёт " : "Ответ дан · ждём подхвата ") + dev + afterLabel,
            bannerTitle: (projActSt === "stalled" ? "Замерло после ответа · нет движения от " : "Ответ записан · ждём подхвата ") + dev + afterLabel,
            hint: "Сообщение оператора получено — автор (" + dev + ") должен возобновить разработку через progress или открыть ревью."
          };
        }
        return {
          tone: "tone-wait",
          hollowDot: true,
          since: sinceDev,
          badge: "Ожидание события на listen · " + dev + afterLabel,
          bannerTitle: "Автор ждёт внешнего события или сообщения · " + dev + afterLabel,
          hint: proj.cli_author_connected
            ? ("Открыто SSE-соединение CLI (" + dev + "). Отправь сообщение оператора, чтобы разбудить автора.")
            : ("Автор (" + dev + ") перевёл проект в ожидание внешнего события между ревью.")
        };
      }

      if (!proj.developer_client && devWs === "waiting_pickup") {
        return {
          tone: projActSt === "stalled" ? "tone-op" : "tone-wait",
          hollowDot: projActSt !== "stalled",
          since: sinceDev,
          badge: projActSt === "stalled" ? "Не подхвачено · ждёт подключения автора" : "Ждёт подключения автора",
          bannerTitle: projActSt === "stalled"
            ? "Проект замер · автор ещё не подключился"
            : "Проект создан · ждёт подключения автора",
          hint: "Скопируй запросы ниже в чаты автора и ревьюера — автор подключится по ссылке /p/" + proj.project_id + " и сразу откроет Сессию № 1 для согласования цели, артефактов и этапов."
        };
      }

      if (hasEmptyPlan || revCount === 0) {
        const initHint = rev
          ? ("Автор (" + dev + ") подключился и открывает Сессию № 1 для согласования формальной цели, артефактов и точек ревью с " + rev + ".")
          : ("Передай постоянную ссылку /p/" + proj.project_id + " во второй чат — автор (" + dev + ") сразу откроет Сессию № 1 для согласования цели, артефактов и этапов.");
        if (devWs === "waiting_pickup") {
          return {
            tone: projActSt === "stalled" ? "tone-op" : "tone-wait",
            hollowDot: projActSt !== "stalled",
            since: sinceDev,
            badge: (projActSt === "stalled"
              ? "Не подхвачено автором · "
              : (hasEmptyPlan ? "Ждём плана от автора · " : "Ждём подхвата автором · ")) + dev,
            bannerTitle: (projActSt === "stalled"
              ? "Сессия № 1 не начата · нет progress от "
              : (hasEmptyPlan ? "План ещё не составлен · ждём " : "Подготовка Сессии № 1 · ждём ")) + dev,
            hint: initHint
          };
        }
        if (projActSt === "stalled") {
          return {
            tone: "tone-op",
            hollowDot: false,
            since: sinceDev,
            badge: "Замерло при подготовке Сессии № 1 · " + dev,
            bannerTitle: "Замерло до открытия Сессии № 1 · давно нет progress от " + dev,
            hint: "Проверь чат " + dev + ": давно не было обновлений progress или старта Сессии № 1."
          };
        }
        return {
          tone: "tone-dev",
          hollowDot: false,
          since: sinceDev,
          badge: (hasEmptyPlan ? "Автор составляет план · " : "Подготовка Сессии № 1 · ") + dev,
          bannerTitle: (hasEmptyPlan ? "Автор составляет план проекта · " : "Подготовка Сессии № 1 · ") + dev,
          hint: initHint
        };
      }

      if (devWs === "waiting_pickup") {
        return {
          tone: projActSt === "stalled" ? "tone-op" : "tone-wait",
          hollowDot: projActSt !== "stalled",
          since: sinceDev,
          badge: (projActSt === "stalled" ? "Не подхвачено автором · " : "Ждём подхвата автором · ") + dev + afterLabel,
          bannerTitle: (projActSt === "stalled" ? "Разработка не подхвачена · нет progress от " : "Ревью закрыто · ждём подхвата ") + dev + afterLabel,
          hint: projActSt === "stalled"
            ? ("Проверь чат " + dev + ": после закрытия ревью автор ещё не подтвердил начало следующего этапа через progress.")
            : ("Автор (" + dev + ") получил итог ревью и должен подтвердить переход к следующему этапу через progress.")
        };
      }
      if (projActSt === "stalled") {
        return {
          tone: "tone-op",
          hollowDot: false,
          since: sinceDev,
          badge: "Замерло · нет движения от " + dev + afterLabel,
          bannerTitle: "Замерло в разработке · давно нет progress от " + dev + afterLabel,
          hint: "Проверь чат " + dev + ": давно не было обновлений progress или открытия следующего ревью."
        };
      }
      let devHint = "";
      if (!rev) {
        devHint = "Передай постоянную ссылку /p/" + proj.project_id + " во второй чат — она действует на все ревью проекта.";
      } else if (proj.cli_reviewer_connected) {
        devHint = "Открыто SSE-соединение CLI (" + rev + "). На следующей контрольной точке автор сам откроет связанное ревью.";
      } else {
        devHint = "Пауза на разработку без тайм-аута. Когда автор откроет следующее ревью, " + rev + " продолжит по этой же ссылке.";
      }
      return {
        tone: "tone-dev",
        hollowDot: false,
        since: sinceDev,
        badge: "Автор в разработке · " + dev + afterLabel,
        bannerTitle: "Автор в разработке · " + dev + afterLabel,
        hint: devHint
      };
    }

    function mergeTurnLists(listA, listB, latestA, latestB) {
      const bySeq = new Map();
      function addTurn(t) {
        if (!t || t.seq === undefined || t.seq === null) return;
        const seq = Number(t.seq);
        const prev = bySeq.get(seq);
        if (!prev) {
          bySeq.set(seq, t);
        } else {
          const combined = Object.assign({}, prev, t);
          if (prev.details && (t.details === undefined || t.details === null)) {
            combined.details = prev.details;
          }
          bySeq.set(seq, combined);
        }
      }
      (Array.isArray(listA) ? listA : []).forEach(addTurn);
      (Array.isArray(listB) ? listB : []).forEach(addTurn);
      addTurn(latestA);
      addTurn(latestB);
      return Array.from(bySeq.values()).sort((x, y) => Number(x.seq || 0) - Number(y.seq || 0));
    }

    function mergeOpMsgLists(listA, listB, latestA, latestB) {
      const byId = new Map();
      function addMsg(m) {
        if (!m || m.id === undefined || m.id === null) return;
        const id = Number(m.id);
        const prev = byId.get(id);
        byId.set(id, prev ? Object.assign({}, prev, m) : m);
      }
      (Array.isArray(listA) ? listA : []).forEach(addMsg);
      (Array.isArray(listB) ? listB : []).forEach(addMsg);
      addMsg(latestA);
      addMsg(latestB);
      return Array.from(byId.values()).sort((x, y) => Number(x.id || 0) - Number(y.id || 0));
    }

    function combineRoomViews(roomA, roomB) {
      if (!roomA && !roomB) return null;
      if (!roomA) {
        return copyOrStampServerTime(
          Object.assign({}, roomB, {
            turns: mergeTurnLists(roomB.turns, null, roomB.latest_turn, null),
            operator_messages: mergeOpMsgLists(roomB.operator_messages, null, roomB.latest_operator_message, null)
          }),
          roomB,
          null
        );
      }
      if (!roomB) {
        return copyOrStampServerTime(
          Object.assign({}, roomA, {
            turns: mergeTurnLists(roomA.turns, null, roomA.latest_turn, null),
            operator_messages: mergeOpMsgLists(roomA.operator_messages, null, roomA.latest_operator_message, null)
          }),
          roomA,
          null
        );
      }
      const seqA = Number(roomA.event_seq || 0);
      const seqB = Number(roomB.event_seq || 0);
      const older = seqB >= seqA ? roomA : roomB;
      const fresher = seqB >= seqA ? roomB : roomA;
      const merged = Object.assign({}, older);
      Object.keys(fresher).forEach((k) => {
        if (fresher[k] !== undefined) {
          merged[k] = fresher[k];
        }
      });
      copyOrStampServerTime(merged, fresher, older);
      merged.turns = mergeTurnLists(older.turns, fresher.turns, older.latest_turn, fresher.latest_turn);
      merged.operator_messages = mergeOpMsgLists(
        older.operator_messages,
        fresher.operator_messages,
        older.latest_operator_message,
        fresher.latest_operator_message
      );
      if (older.ball === "done" && merged.ball !== "done") {
        merged.ball = "done";
        merged.work_state = "done";
      }
      return merged;
    }

    function applyIrreversibleProjectCompletion(projObj, fallbackProj) {
      if (!projObj || !projObj.project_id) return projObj;
      const pid = projObj.project_id;
      const fb = (fallbackProj && fallbackProj.project_id === pid) ? fallbackProj : null;
      const isObjDone = projObj.status === "completed" || projObj.phase === "completed";
      const isFbDone = Boolean(fb && (fb.status === "completed" || fb.phase === "completed"));
      if (isObjDone || isFbDone) {
        knownCompletedProjectIds.add(pid);
      }
      if (!knownCompletedProjectIds.has(pid)) {
        return projObj;
      }
      const nextCompletedBy = projObj.completed_by || (fb && fb.completed_by) || null;
      const nextApproved = Boolean(projObj.approved_by_reviewer === true || (fb && fb.approved_by_reviewer === true));
      const nextCompletedAt = projObj.completed_at || (fb && fb.completed_at) || null;
      const nextSummary = projObj.completion_summary || (fb && fb.completion_summary) || "";
      if (
        projObj.status === "completed"
        && projObj.phase === "completed"
        && !projObj.active_room_id
        && !projObj.active_room
        && projObj.completed_by === nextCompletedBy
        && Boolean(projObj.approved_by_reviewer) === nextApproved
        && projObj.completed_at === nextCompletedAt
        && (projObj.completion_summary || "") === nextSummary
      ) {
        return projObj;
      }
      return Object.assign({}, projObj, {
        status: "completed",
        phase: "completed",
        active_room_id: null,
        active_room: null,
        completed_by: nextCompletedBy,
        approved_by_reviewer: nextApproved,
        completed_at: nextCompletedAt,
        completion_summary: nextSummary
      });
    }

    function mergeArtifactLists(fresherArts, olderArts) {
      if (!Array.isArray(fresherArts)) {
        return Array.isArray(olderArts) ? olderArts.slice() : [];
      }
      const olderByKey = new Map();
      (Array.isArray(olderArts) ? olderArts : []).forEach((oldItem) => {
        if (oldItem && oldItem.key) {
          olderByKey.set(String(oldItem.key), oldItem);
        }
      });
      return fresherArts.map((item) => {
        if (!item || !item.key) return item;
        const copy = Object.assign({}, item);
        if (!copy.has_content) {
          copy.content = "";
          return copy;
        }
        if (typeof copy.content === "string" && copy.content.length > 0) {
          return copy;
        }
        const prev = olderByKey.get(String(copy.key));
        if (prev && typeof prev.content === "string" && prev.content.length > 0) {
          const freshHash = String(copy.content_sha256 || "");
          const prevHash = String(prev.content_sha256 || "");
          const hashMatches = Boolean(freshHash && prevHash && freshHash === prevHash);
          const fallbackTsMatches = Boolean(
            !freshHash
            && !prevHash
            && Number(copy.updated_at || 0) > 0
            && Number(copy.updated_at) === Number(prev.updated_at)
          );
          if (hashMatches || fallbackTsMatches) {
            copy.content = prev.content;
            return copy;
          }
        }
        delete copy.content;
        return copy;
      });
    }

    function isDetailCaughtUpToProject(detProj, mergedProj) {
      if (!detProj || !mergedProj || detProj.project_id !== mergedProj.project_id) {
        return false;
      }
      const mergedDone = mergedProj.status === "completed" || mergedProj.phase === "completed";
      if (mergedDone) {
        const detHasCompletionMeta = Boolean(
          (detProj.status === "completed" || detProj.phase === "completed")
          && (detProj.completed_by || detProj.approved_by_reviewer === true || detProj.completed_at || detProj.completion_summary)
        );
        if (!detHasCompletionMeta) {
          return false;
        }
      }
      const mergedArts = Array.isArray(mergedProj.artifacts) ? mergedProj.artifacts : [];
      if (mergedArts.some((a) => Boolean(a && a.has_content && typeof a.content !== "string"))) {
        return false;
      }
      const detSeq = Number(detProj.event_seq || 0);
      const curSeq = Number(mergedProj.event_seq || 0);
      if (detSeq < curSeq) {
        // Only cli_presence increments project.event_seq without altering state_version, review_count,
        // status, pause flags, goal_spec, active_room_id, participants, last_operator_msg_id, updated_at, or rooms.
        if (
          Number(mergedProj.state_version || 0) !== Number(detProj.state_version || 0)
          || Number(mergedProj.review_count || 0) !== Number(detProj.review_count || 0)
          || String(mergedProj.status || "") !== String(detProj.status || "")
          || String(mergedProj.phase || "") !== String(detProj.phase || "")
          || Boolean(mergedProj.operator_paused) !== Boolean(detProj.operator_paused)
          || String(mergedProj.pause_reason || "") !== String(detProj.pause_reason || "")
          || String(mergedProj.goal_spec || "") !== String(detProj.goal_spec || "")
          || String(mergedProj.active_room_id || "") !== String(detProj.active_room_id || "")
          || String(mergedProj.developer_client || "") !== String(detProj.developer_client || "")
          || String(mergedProj.reviewer_client || "") !== String(detProj.reviewer_client || "")
          || Number(mergedProj.last_operator_msg_id || 0) !== Number(detProj.last_operator_msg_id || 0)
          || Number(mergedProj.updated_at || 0) !== Number(detProj.updated_at || 0)
        ) {
          return false;
        }
      }
      const detRevs = Array.isArray(detProj.reviews) ? detProj.reviews : [];
      const mergedRevs = Array.isArray(mergedProj.reviews) ? mergedProj.reviews : [];
      if (mergedRevs.length < Number(mergedProj.review_count || 0) || detRevs.length < mergedRevs.length) {
        return false;
      }
      const detRevById = new Map();
      detRevs.forEach((dr) => {
        if (dr && dr.room_id) detRevById.set(dr.room_id, dr);
      });
      for (let i = 0; i < mergedRevs.length; i += 1) {
        const mr = mergedRevs[i];
        const dr = mr && mr.room_id ? detRevById.get(mr.room_id) : null;
        if (!dr) return false;
        if (Number(mr.event_seq || 0) > Number(dr.event_seq || 0)) return false;
        if ((dr.turns || []).length < Number(mr.turn_count || 0)) return false;
      }
      return true;
    }

    function normalizePauseReason(raw) {
      return String(raw || "").trim().replace(/\\s+/g, " ");
    }

    function reconcilePendingPauseWithProject(projectId, projObj) {
      const pend = pendingPauseVerifyByProject.get(projectId);
      if (!pend || !projObj) return false;
      if (Number(projObj.event_seq || 0) < Number(pend.baselineSeq || 0)) {
        return false;
      }
      if (Boolean(projObj.operator_paused) !== Boolean(pend.wantPaused)) {
        return false;
      }
      if (pend.wantPaused && pend.includeReasonDraft) {
        const serverNorm = normalizePauseReason(projObj.pause_reason);
        if (pend.normReason && serverNorm !== pend.normReason) {
          return false;
        }
        const curDraftNorm = normalizePauseReason(pauseReasonDraftByProject.get(projectId));
        if (curDraftNorm === pend.normReason) {
          pauseReasonDraftByProject.delete(projectId);
        }
      }
      pauseErrorByProject.delete(projectId);
      pendingPauseVerifyByProject.delete(projectId);
      return true;
    }

    function sortProjects(list) {
      return list.slice().sort((a, b) => {
        const aDone = a.status === "completed" ? 1 : 0;
        const bDone = b.status === "completed" ? 1 : 0;
        if (aDone !== bDone) return aDone - bDone;
        return (b.updated_at || 0) - (a.updated_at || 0);
      });
    }

    function upsertProjectSummary(updated) {
      if (!updated || !updated.project_id) return;
      if (updated.status === "completed" || updated.phase === "completed") {
        knownCompletedProjectIds.add(updated.project_id);
      }
      if (updated.active_room) {
        upsertRoomSummary(updated.active_room);
      }
      if (updated.latest_room) {
        upsertRoomSummary(updated.latest_room);
      }
      (updated.reviews || []).forEach((r) => upsertRoomSummary(r));
      const idx = projects.findIndex((p) => p.project_id === updated.project_id);
      if (idx >= 0) {
        const prev = projects[idx];
        if (prev.status === "completed" || prev.phase === "completed") {
          knownCompletedProjectIds.add(updated.project_id);
        }
        const prevSeq = Number(prev.event_seq || 0);
        const nextSeq = Number(updated.event_seq || 0);
        if (nextSeq < prevSeq) {
          return;
        }
        const merged = Object.assign({}, prev);
        Object.keys(updated).forEach((k) => {
          if (updated[k] !== undefined) {
            merged[k] = updated[k];
          }
        });
        if (Array.isArray(updated.artifacts)) {
          merged.artifacts = mergeArtifactLists(updated.artifacts, prev.artifacts);
        }
        if (!Array.isArray(updated.reviews) && Array.isArray(prev.reviews)) {
          const accRevs = prev.reviews.slice();
          [updated.active_room, updated.latest_room].forEach((cand) => {
            if (cand && cand.room_id) {
              const rIdx = accRevs.findIndex((x) => x.room_id === cand.room_id);
              if (rIdx >= 0) accRevs[rIdx] = combineRoomViews(cand, accRevs[rIdx]);
              else accRevs.unshift(combineRoomViews(null, cand));
            }
          });
          merged.reviews = accRevs;
        }
        if (!Array.isArray(updated.operator_messages)) {
          const accOps = mergeOpMsgLists(
            prev.operator_messages,
            null,
            prev.latest_operator_message,
            updated.latest_operator_message
          );
          if (accOps.length > 0 || Array.isArray(prev.operator_messages)) {
            merged.operator_messages = accOps;
          }
        }
        projects[idx] = copyOrStampServerTime(
          applyIrreversibleProjectCompletion(merged, prev),
          updated,
          prev
        );
        reconcilePendingPauseWithProject(updated.project_id, projects[idx]);
      } else {
        const addedProj = copyOrStampServerTime(
          applyIrreversibleProjectCompletion(updated, null),
          updated,
          null
        );
        projects.push(addedProj);
        reconcilePendingPauseWithProject(updated.project_id, addedProj);
      }
      projects = sortProjects(projects);
    }

    function mergeProjectForDetailView(projectId) {
      const sumProj = projects.find((p) => p.project_id === projectId) || null;
      const detProj = (activeProjectDetail && activeProjectDetail.project_id === projectId) ? activeProjectDetail : null;
      if (!sumProj && !detProj) return null;

      const knownProjRooms = rooms.filter((r) => Boolean(r && r.project_id === projectId && r.room_id));
      if (!sumProj) {
        const hydratedOnlyDet = (detProj.reviews || []).map(
          (r) => combineRoomViews(mergeRoomForDetailView(r.room_id), r)
        );
        return copyOrStampServerTime(
          applyIrreversibleProjectCompletion(
            Object.assign({}, detProj, {
              reviews: hydratedOnlyDet,
              artifacts: mergeArtifactLists(detProj.artifacts || [], null)
            }),
            detProj
          ),
          detProj,
          null
        );
      }
      if (!detProj) {
        const fbMap = new Map();
        function putFallbackRoom(r) {
          if (!r || !r.room_id) return;
          const withGlobal = combineRoomViews(mergeRoomForDetailView(r.room_id), r);
          fbMap.set(r.room_id, combineRoomViews(fbMap.get(r.room_id) || null, withGlobal));
        }
        knownProjRooms.forEach(putFallbackRoom);
        (sumProj.reviews || []).forEach(putFallbackRoom);
        [sumProj.active_room, sumProj.latest_room].forEach(putFallbackRoom);
        const fbRevs = Array.from(fbMap.values()).sort(
          (a, b) => (Number(b.review_number || 0) - Number(a.review_number || 0)) || ((b.created_at || 0) - (a.created_at || 0))
        );
        const fbOps = mergeOpMsgLists(sumProj.operator_messages, null, sumProj.latest_operator_message, null);
        const fbActiveRoom = sumProj.active_room_id
          ? (fbMap.get(sumProj.active_room_id) || combineRoomViews(null, sumProj.active_room))
          : null;
        return copyOrStampServerTime(
          applyIrreversibleProjectCompletion(
            Object.assign({}, sumProj, {
              active_room: fbActiveRoom,
              reviews: fbRevs,
              operator_messages: fbOps,
              artifacts: mergeArtifactLists(sumProj.artifacts || [], null)
            }),
            sumProj
          ),
          sumProj,
          null
        );
      }
      const sumSeq = Number(sumProj.event_seq || 0);
      const detSeq = Number(detProj.event_seq || 0);
      const fresher = sumSeq > detSeq ? sumProj : detProj;
      const older = sumSeq > detSeq ? detProj : sumProj;
      const authBaseReviews = Array.isArray(fresher.reviews)
        ? fresher.reviews
        : (detProj.reviews || []);
      const authBaseSeq = Array.isArray(fresher.reviews)
        ? Number(fresher.event_seq || 0)
        : detSeq;

      const revMap = new Map();
      authBaseReviews.forEach((r) => {
        if (r && r.room_id) {
          revMap.set(r.room_id, combineRoomViews(null, r));
        }
      });
      function mergeCandidateRoom(r) {
        if (!r || !r.room_id) return;
        if (!revMap.has(r.room_id) && Number(r.event_seq || 0) <= authBaseSeq) {
          return;
        }
        const withGlobal = combineRoomViews(mergeRoomForDetailView(r.room_id), r);
        const prev = revMap.get(r.room_id) || null;
        revMap.set(r.room_id, prev ? combineRoomViews(withGlobal, prev) : withGlobal);
      }
      knownProjRooms.forEach(mergeCandidateRoom);
      (sumProj.reviews || []).forEach(mergeCandidateRoom);
      [detProj.active_room, detProj.latest_room, sumProj.active_room, sumProj.latest_room].forEach(mergeCandidateRoom);

      const mergedReviews = Array.from(revMap.values()).sort(
        (a, b) => (Number(b.review_number || 0) - Number(a.review_number || 0)) || ((b.created_at || 0) - (a.created_at || 0))
      );

      const baseOps = mergeOpMsgLists(
        detProj.operator_messages,
        sumProj.operator_messages,
        detProj.latest_operator_message,
        sumProj.latest_operator_message
      );

      const mergedActiveRoom = fresher.active_room_id
        ? (revMap.get(fresher.active_room_id) || mergeRoomForDetailView(fresher.active_room_id) || combineRoomViews(null, fresher.active_room))
        : null;
      const mergedProj = Object.assign({}, detProj);
      Object.keys(fresher).forEach((k) => {
        if (fresher[k] !== undefined) {
          mergedProj[k] = fresher[k];
        }
      });
      mergedProj.artifacts = mergeArtifactLists(
        Array.isArray(fresher.artifacts) ? fresher.artifacts : (older.artifacts || []),
        older.artifacts
      );
      mergedProj.active_room = mergedActiveRoom;
      mergedProj.reviews = mergedReviews;
      mergedProj.operator_messages = baseOps;
      return copyOrStampServerTime(
        applyIrreversibleProjectCompletion(mergedProj, detProj),
        fresher,
        older
      );
    }

    async function toggleProjectPause(projectId, wantPaused, opts) {
      if (!projectId || togglingPauseProjectIds.has(projectId)) return;
      const includeReasonDraft = Boolean(opts && opts.includeReasonDraft);
      const normReason = (wantPaused && includeReasonDraft)
        ? normalizePauseReason(pauseReasonDraftByProject.get(projectId))
        : "";
      const curKnownBefore = mergeProjectForDetailView(projectId);
      const baselineSeq = curKnownBefore ? Number(curKnownBefore.event_seq || 0) : 0;
      const attemptToken = {};
      pendingPauseVerifyByProject.set(projectId, {
        token: attemptToken,
        wantPaused: Boolean(wantPaused),
        includeReasonDraft: includeReasonDraft,
        normReason: normReason,
        baselineSeq: baselineSeq
      });
      togglingPauseProjectIds.add(projectId);
      pauseErrorByProject.delete(projectId);
      render();

      function handleInterruptedPauseAttempt(prefixText) {
        const curPend = pendingPauseVerifyByProject.get(projectId);
        const alreadyReconciled = !curPend || curPend.token !== attemptToken;
        if (!alreadyReconciled && !reconcilePendingPauseWithProject(projectId, mergeProjectForDetailView(projectId))) {
          pauseErrorByProject.set(
            projectId,
            prefixText + (
              wantPaused
                ? " — если проект ещё не на паузе, нажми «Пауза» ещё раз."
                : " — если пауза ещё не снята, нажми «Продолжить» ещё раз."
            )
          );
        }
        render();
      }

      const endpoint = "/api/projects/" + encodeURIComponent(projectId) + (wantPaused ? "/pause" : "/resume");
      const reqBody = (wantPaused && normReason)
        ? { paused: true, reason: normReason }
        : { paused: Boolean(wantPaused) };
      try {
        const resp = await fetch(endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(reqBody)
        });
        if (resp.status === 401) {
          togglingPauseProjectIds.delete(projectId);
          if ((pendingPauseVerifyByProject.get(projectId) || {}).token === attemptToken) {
            pendingPauseVerifyByProject.delete(projectId);
          }
          needsLogin = true;
          render();
          return;
        }
        let data = null;
        let bodyReadFailed = false;
        try {
          data = await resp.json();
        } catch (e) {
          bodyReadFailed = true;
          data = {};
        }
        togglingPauseProjectIds.delete(projectId);
        if (!resp.ok) {
          if ((pendingPauseVerifyByProject.get(projectId) || {}).token === attemptToken) {
            pendingPauseVerifyByProject.delete(projectId);
          }
          const gotClosed = resp.status === 409 && Boolean(data && data.code === "project_closed");
          if (gotClosed) {
            knownCompletedProjectIds.add(projectId);
            const pIdx = projects.findIndex((p) => p.project_id === projectId);
            if (pIdx >= 0) {
              projects[pIdx] = applyIrreversibleProjectCompletion(projects[pIdx], null);
            }
            if (activeProjectDetail && activeProjectDetail.project_id === projectId) {
              activeProjectDetail = applyIrreversibleProjectCompletion(activeProjectDetail, null);
            }
            if (currentRouteProjectId() === projectId) {
              loadProjectDetail(projectId);
            }
          }
          pauseErrorByProject.set(
            projectId,
            gotClosed
              ? "Проект уже завершён."
              : ((data && data.error) || ("HTTP " + resp.status))
          );
          render();
          return;
        }
        if (bodyReadFailed || !data || !data.project) {
          handleInterruptedPauseAttempt("Ответ сервера оборвался");
          return;
        }
        const sanitized = applyIrreversibleProjectCompletion(data.project, activeProjectDetail);
        upsertProjectSummary(sanitized);
        reconcilePendingPauseWithProject(projectId, sanitized);
        if ((pendingPauseVerifyByProject.get(projectId) || {}).token === attemptToken) {
          pendingPauseVerifyByProject.delete(projectId);
        }
        pauseErrorByProject.delete(projectId);
        if (wantPaused && includeReasonDraft && normalizePauseReason(pauseReasonDraftByProject.get(projectId)) === normReason) {
          pauseReasonDraftByProject.delete(projectId);
        }
        if (currentRouteProjectId() === projectId) {
          const curSeq = (activeProjectDetail && activeProjectDetail.project_id === projectId)
            ? Number(activeProjectDetail.event_seq || 0)
            : 0;
          if (!activeProjectDetail || activeProjectDetail.project_id !== projectId || Number(sanitized.event_seq || 0) >= curSeq) {
            const prevArts = activeProjectDetail && activeProjectDetail.project_id === projectId
              ? activeProjectDetail.artifacts
              : null;
            activeProjectDetail = Object.assign({}, sanitized, {
              artifacts: mergeArtifactLists(sanitized.artifacts || [], prevArts)
            });
          }
        }
        render();
      } catch (e) {
        togglingPauseProjectIds.delete(projectId);
        handleInterruptedPauseAttempt("Ошибка сети");
      }
    }

    async function submitProjectOperatorMessage(projectId) {
      const draftKey = "p:" + projectId;
      if (sendingMessageRooms.has(draftKey)) return;
      const sentRawDraft = draftMessages.get(draftKey) || "";
      const trimmed = sentRawDraft.trim();
      if (!trimmed) return;

      const prevPending = pendingMessageReqIds.get(draftKey);
      const projObj = mergeProjectForDetailView(projectId);
      const isExactRetry = Boolean(prevPending && prevPending.text === trimmed);
      const targetRole = isExactRetry ? prevPending.targetRole : inferDraftTargetRole(projObj, trimmed);
      const reqId = isExactRetry ? prevPending.reqId : makeClientRequestId();
      pendingMessageReqIds.set(draftKey, { text: trimmed, targetRole: targetRole, reqId: reqId });
      sendingMessageRooms.add(draftKey);
      messageErrorByRoom.delete(draftKey);
      render();

      try {
        const resp = await fetch("/api/projects/" + encodeURIComponent(projectId) + "/messages", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text: trimmed, target_role: targetRole, request_id: reqId })
        });
        if (resp.status === 401) {
          sendingMessageRooms.delete(draftKey);
          needsLogin = true;
          render();
          return;
        }
        let data = null;
        let bodyReadFailed = false;
        try {
          data = await resp.json();
        } catch (e) {
          bodyReadFailed = true;
          data = {};
        }
        sendingMessageRooms.delete(draftKey);
        if (!resp.ok) {
          const latestProj = mergeProjectForDetailView(projectId);
          const gotProjectClosedCode = resp.status === 409 && Boolean(data && data.code === "project_closed");
          const isClosed409 = gotProjectClosedCode || (
            resp.status === 409 && Boolean(latestProj && latestProj.status === "completed")
          );
          if (gotProjectClosedCode) {
            knownCompletedProjectIds.add(projectId);
            const pIdx = projects.findIndex((p) => p.project_id === projectId);
            if (pIdx >= 0) {
              projects[pIdx] = applyIrreversibleProjectCompletion(projects[pIdx], null);
            }
            if (activeProjectDetail && activeProjectDetail.project_id === projectId) {
              activeProjectDetail = applyIrreversibleProjectCompletion(activeProjectDetail, null);
            }
            if (currentRouteProjectId() === projectId) {
              loadProjectDetail(projectId);
            }
          }
          messageErrorByRoom.set(
            draftKey,
            isClosed409
              ? "Проект завершён. Сообщение не отправлено."
              : ((data && data.error) || ("HTTP " + resp.status))
          );
          render();
          return;
        }
        if (bodyReadFailed || !data || typeof data !== "object") {
          const latestProj = mergeProjectForDetailView(projectId);
          messageErrorByRoom.set(
            draftKey,
            (latestProj && latestProj.status === "completed")
              ? "Проект завершён, связь оборвалась до подтверждения доставки."
              : "Ответ сервера оборвался — нажми ещё раз для безопасного повтора."
          );
          render();
          return;
        }
        const curPending = pendingMessageReqIds.get(draftKey);
        if (curPending && curPending.reqId === reqId) {
          pendingMessageReqIds.delete(draftKey);
        }
        messageErrorByRoom.delete(draftKey);
        const currentDraftNow = draftMessages.get(draftKey) || "";
        if (currentDraftNow === sentRawDraft) {
          draftMessages.delete(draftKey);
          expandedComposerRooms.delete(draftKey);
        }
        if (data && data.project) {
          const sanitizedPostProj = applyIrreversibleProjectCompletion(data.project, activeProjectDetail);
          upsertProjectSummary(sanitizedPostProj);
          if (currentRouteProjectId() === projectId) {
            const curSeq = (activeProjectDetail && activeProjectDetail.project_id === projectId)
              ? Number(activeProjectDetail.event_seq || 0)
              : 0;
            if (!activeProjectDetail || activeProjectDetail.project_id !== projectId || Number(sanitizedPostProj.event_seq || 0) >= curSeq) {
              activeProjectDetail = sanitizedPostProj;
            } else if (activeProjectDetail && data.message) {
              const ops = (activeProjectDetail.operator_messages || []).slice();
              if (!ops.some((m) => m.id === data.message.id)) {
                ops.push(data.message);
                ops.sort((a, b) => a.id - b.id);
                activeProjectDetail = Object.assign({}, activeProjectDetail, { operator_messages: ops });
              }
            }
          }
        }
        render();
      } catch (e) {
        sendingMessageRooms.delete(draftKey);
        const latestProj = mergeProjectForDetailView(projectId);
        messageErrorByRoom.set(
          draftKey,
          (latestProj && latestProj.status === "completed")
            ? "Проект завершён, связь оборвалась до подтверждения доставки."
            : "Ошибка сети — нажми ещё раз для безопасного повтора."
        );
        render();
      }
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
      copyOrStampServerTime(updated, updated, null);
      const idx = rooms.findIndex((r) => r.room_id === updated.room_id);
      if (idx >= 0) {
        const prev = rooms[idx];
        const prevSeq = Number(prev.event_seq || 0);
        const nextSeq = Number(updated.event_seq || 0);
        if (nextSeq < prevSeq) {
          return;
        }
        rooms[idx] = Array.isArray(updated.turns)
          ? combineRoomViews(prev, updated)
          : combineRoomViews(updated, prev);
      } else {
        rooms.push(updated);
      }
      rooms = sortRooms(rooms);
    }

    function mergeRoomForDetailView(roomId) {
      const sumRoom = rooms.find((r) => r.room_id === roomId) || null;
      const detRoom = (activeRoomDetail && activeRoomDetail.room_id === roomId) ? activeRoomDetail : null;
      return combineRoomViews(sumRoom, detRoom);
    }

    async function submitOperatorMessage(roomId) {
      if (sendingMessageRooms.has(roomId)) return;
      const sentRawDraft = draftMessages.get(roomId) || "";
      const trimmed = sentRawDraft.trim();
      if (!trimmed) return;

      const prevPending = pendingMessageReqIds.get(roomId);
      const roomObj = mergeRoomForDetailView(roomId);
      const isExactRetry = Boolean(prevPending && prevPending.text === trimmed);
      const targetRole = isExactRetry ? prevPending.targetRole : inferDraftTargetRole(roomObj, trimmed);
      const reqId = isExactRetry ? prevPending.reqId : makeClientRequestId();
      pendingMessageReqIds.set(roomId, { text: trimmed, targetRole: targetRole, reqId: reqId });
      sendingMessageRooms.add(roomId);
      messageErrorByRoom.delete(roomId);
      render();

      try {
        const resp = await fetch("/api/rooms/" + encodeURIComponent(roomId) + "/messages", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text: trimmed, target_role: targetRole, request_id: reqId })
        });
        if (resp.status === 401) {
          sendingMessageRooms.delete(roomId);
          needsLogin = true;
          render();
          return;
        }
        let data = null;
        let bodyReadFailed = false;
        try {
          data = await resp.json();
        } catch (e) {
          bodyReadFailed = true;
          data = {};
        }
        sendingMessageRooms.delete(roomId);
        if (!resp.ok) {
          const latestNow = mergeRoomForDetailView(roomId);
          const gotRoomClosedCode = resp.status === 409 && Boolean(data && data.code === "room_closed");
          const isClosed409 = gotRoomClosedCode || (
            resp.status === 409 && Boolean(latestNow && latestNow.ball === "done")
          );
          if (gotRoomClosedCode) {
            const rIdx = rooms.findIndex((r) => r.room_id === roomId);
            if (rIdx >= 0) {
              rooms[rIdx] = Object.assign({}, rooms[rIdx], { ball: "done", work_state: "done" });
            }
            if (activeRoomDetail && activeRoomDetail.room_id === roomId) {
              activeRoomDetail = Object.assign({}, activeRoomDetail, { ball: "done", work_state: "done" });
            }
            if (currentRouteRoomId() === roomId) {
              loadRoomDetail(roomId);
            }
          }
          messageErrorByRoom.set(
            roomId,
            isClosed409
              ? "Комната закрыта. Сообщение не отправлено."
              : ((data && data.error) || ("HTTP " + resp.status))
          );
          render();
          return;
        }
        if (bodyReadFailed || !data || typeof data !== "object") {
          const latestNow = mergeRoomForDetailView(roomId);
          messageErrorByRoom.set(
            roomId,
            (latestNow && latestNow.ball === "done")
              ? "Комната закрыта, связь оборвалась до подтверждения доставки."
              : "Ответ сервера оборвался — нажми ещё раз для безопасного повтора."
          );
          render();
          return;
        }
        const curPending = pendingMessageReqIds.get(roomId);
        if (curPending && curPending.reqId === reqId) {
          pendingMessageReqIds.delete(roomId);
        }
        messageErrorByRoom.delete(roomId);
        const currentDraftNow = draftMessages.get(roomId) || "";
        if (currentDraftNow === sentRawDraft) {
          draftMessages.delete(roomId);
          expandedComposerRooms.delete(roomId);
        }
        if (data && data.room) {
          upsertRoomSummary(data.room);
          if (currentRouteRoomId() === roomId) {
            const curSeq = (activeRoomDetail && activeRoomDetail.room_id === roomId)
              ? Number(activeRoomDetail.event_seq || 0)
              : 0;
            if (!activeRoomDetail || activeRoomDetail.room_id !== roomId || Number(data.room.event_seq || 0) >= curSeq) {
              activeRoomDetail = data.room;
            } else if (activeRoomDetail && data.message) {
              const ops = (activeRoomDetail.operator_messages || []).slice();
              if (!ops.some((m) => m.id === data.message.id)) {
                ops.push(data.message);
                ops.sort((a, b) => a.id - b.id);
                activeRoomDetail = Object.assign({}, activeRoomDetail, { operator_messages: ops });
              }
            }
          }
        }
        render();
      } catch (e) {
        sendingMessageRooms.delete(roomId);
        const latestNow = mergeRoomForDetailView(roomId);
        messageErrorByRoom.set(
          roomId,
          (latestNow && latestNow.ball === "done")
            ? "Комната закрыта, связь оборвалась до подтверждения доставки."
            : "Ошибка сети — нажми ещё раз для безопасного повтора."
        );
        render();
      }
    }

    function makeSummaryGrid(leftLabel, leftText, rightLabel, rightText) {
      const grid = document.createElement("div");
      const single = !rightLabel;
      grid.className = "summary-grid" + (single ? " single" : "");

      const left = document.createElement("div");
      left.className = "summary-col";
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
        right.className = "summary-col";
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

    function appendBoldRuns(parent, segment) {
      const re = /\\*\\*([^*]+)\\*\\*/g;
      let lastIdx = 0;
      let m;
      while ((m = re.exec(segment)) !== null) {
        if (m.index > lastIdx) {
          const preSpan = document.createElement("span");
          preSpan.textContent = segment.slice(lastIdx, m.index);
          parent.appendChild(preSpan);
        }
        const strong = document.createElement("strong");
        strong.className = "raw-strong";
        strong.textContent = m[1];
        parent.appendChild(strong);
        lastIdx = m.index + m[0].length;
      }
      if (lastIdx < segment.length) {
        const tailSpan = document.createElement("span");
        tailSpan.textContent = segment.slice(lastIdx);
        parent.appendChild(tailSpan);
      }
    }

    function appendInlineCodeFormatted(parent, text) {
      const str = String(text || "");
      const re = /(`+)([^\\n]+?)\\1/g;
      let lastIdx = 0;
      let m;
      while ((m = re.exec(str)) !== null) {
        if (m.index > lastIdx) {
          appendBoldRuns(parent, str.slice(lastIdx, m.index));
        }
        const code = document.createElement("code");
        code.className = "raw-inline-code mono";
        code.textContent = m[2];
        parent.appendChild(code);
        lastIdx = m.index + m[0].length;
      }
      if (lastIdx < str.length) {
        appendBoldRuns(parent, str.slice(lastIdx));
      }
    }

    function renderStructuredDetails(container, rawText) {
      const lines = String(rawText || "").split("\\n");
      let inFence = false;
      let fenceTicks = "";
      let fenceOpenLine = "";
      let fenceBuf = [];
      let paraBuf = [];

      function flushPara() {
        if (paraBuf.length === 0) return;
        const p = document.createElement("div");
        p.className = "raw-p";
        appendInlineCodeFormatted(p, paraBuf.join("\\n"));
        container.appendChild(p);
        paraBuf = [];
      }

      for (let i = 0; i < lines.length; i += 1) {
        const line = lines[i];
        const trimmed = line.trim();

        if (!inFence) {
          const singleFence = trimmed.match(/^(`{3,})\\s*(.+?)\\s*\\1$/);
          if (singleFence) {
            flushPara();
            const pre = document.createElement("pre");
            pre.className = "raw-pre mono";
            pre.textContent = singleFence[2];
            container.appendChild(pre);
            continue;
          }
          const openFence = trimmed.match(/^(`{3,})([A-Za-z0-9_+.-]*)\\s*$/);
          if (openFence) {
            flushPara();
            inFence = true;
            fenceTicks = openFence[1];
            fenceOpenLine = line;
            fenceBuf = [];
            continue;
          }
        } else {
          const closeRe = new RegExp("^`" + "{" + fenceTicks.length + ",}\\\\s*$");
          if (closeRe.test(trimmed)) {
            const pre = document.createElement("pre");
            pre.className = "raw-pre mono";
            pre.textContent = fenceBuf.join("\\n");
            container.appendChild(pre);
            inFence = false;
            fenceTicks = "";
            fenceOpenLine = "";
            fenceBuf = [];
            continue;
          }
          fenceBuf.push(line);
          continue;
        }

        if (!trimmed) {
          flushPara();
          continue;
        }
        const hMatch = trimmed.match(/^(#{1,4})\\s+(.+)$/);
        if (hMatch) {
          flushPara();
          const h = document.createElement("div");
          h.className = "raw-h";
          appendInlineCodeFormatted(h, hMatch[2]);
          container.appendChild(h);
          continue;
        }
        const olMatch = line.match(/^\\s*(\\d+[.)])\\s+(.+)$/);
        if (olMatch) {
          flushPara();
          const ol = document.createElement("div");
          ol.className = "raw-ol";
          const numSpan = document.createElement("span");
          numSpan.className = "raw-ol-num mono";
          numSpan.textContent = olMatch[1];
          const bodySpan = document.createElement("span");
          bodySpan.className = "raw-ol-body";
          appendInlineCodeFormatted(bodySpan, olMatch[2]);
          ol.append(numSpan, bodySpan);
          container.appendChild(ol);
          continue;
        }
        const ulMatch = line.match(/^\\s*[-*]\\s+(.+)$/);
        if (ulMatch) {
          flushPara();
          const li = document.createElement("div");
          li.className = "raw-li";
          appendInlineCodeFormatted(li, ulMatch[1]);
          container.appendChild(li);
          continue;
        }
        paraBuf.push(line);
      }
      flushPara();
      if (inFence) {
        // Unclosed fence: preserve raw original text including opening fence line so nothing is ever lost!
        const pre = document.createElement("pre");
        pre.className = "raw-pre mono";
        pre.textContent = [fenceOpenLine].concat(fenceBuf).join("\\n");
        container.appendChild(pre);
      }
    }

    function renderTopBar() {
      const standaloneRooms = rooms.filter((r) => !r.project_id);
      const activeRoomsList = standaloneRooms.filter((r) => r.ball !== "done");
      const activeProjList = projects.filter((p) => p.status !== "completed" && p.phase !== "completed");
      const countTag = document.getElementById("topCountTag");
      if (needsLogin) {
        countTag.textContent = "требуется вход";
      } else {
        countTag.textContent = "проектов: " + activeProjList.length + "/" + projects.length
          + " · сессий: " + activeRoomsList.length + "/" + standaloneRooms.length;
      }

      const routeProjId = currentRouteProjectId();
      const routeId = currentRouteRoomId();
      const navProjBtn = document.getElementById("navProjectsScreenBtn");
      const navSessBtn = document.getElementById("navSessionsScreenBtn");
      if (navProjBtn && navSessBtn) {
        let activeScreenCtx = currentOverviewScreen();
        if (routeProjId) {
          activeScreenCtx = "projects";
        } else if (routeId) {
          const curR = mergeRoomForDetailView(routeId);
          activeScreenCtx = (curR && curR.project_id) ? "projects" : "sessions";
        }
        navProjBtn.textContent = needsLogin
          ? "Проекты"
          : ("Проекты (" + activeProjList.length + "/" + projects.length + ")");
        navSessBtn.textContent = needsLogin
          ? "Разовые сессии"
          : ("Разовые сессии (" + activeRoomsList.length + "/" + standaloneRooms.length + ")");
        navProjBtn.className = "top-screen-btn" + (activeScreenCtx === "projects" ? " active" : "");
        navSessBtn.className = "top-screen-btn" + (activeScreenCtx === "sessions" ? " active" : "");
      }

      const topRoles = document.getElementById("topRoomRoles");
      if (topRoles) {
        topRoles.replaceChildren();
        if (!needsLogin && routeProjId) {
          const proj = mergeProjectForDetailView(routeProjId);
          if (proj) {
            const ar = proj.active_room;
            const badges = makeRoleBadgesNodes(proj, {
              effectiveBall: ar ? ar.ball : null,
              phase: proj.phase,
              cliAuthorConnected: Boolean(proj.cli_author_connected),
              cliReviewerConnected: Boolean(proj.cli_reviewer_connected)
            });
            badges.forEach((b) => topRoles.appendChild(b));
          }
        } else if (!needsLogin && routeId) {
          const room = mergeRoomForDetailView(routeId);
          if (room) {
            const badges = makeRoleBadgesNodes(room);
            badges.forEach((b) => topRoles.appendChild(b));
          }
        }
      }
    }

    function renderLogin(root) {
      const card = document.createElement("div");
      card.id = "authLoginCard";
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
      inp.id = "authTokenInput";
      inp.className = "auth-input";
      inp.placeholder = "Токен сервера (admin.token)";
      inp.value = authTokenDraft;
      inp.addEventListener("input", () => {
        authTokenDraft = inp.value;
      });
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
        authTokenDraft = "";
        needsLogin = false;
        render();
        await boot();
      });

      form.append(inp, btn);
      card.append(h, p, form, err);
      root.appendChild(card);
    }

    function describeProjectOverviewSummary(proj) {
      const doneItems = proj.done_items || [];
      const remItems = proj.remaining_items || [];
      const defItems = proj.deferred_items || [];
      const isCompleted = proj.status === "completed" || proj.phase === "completed";
      const hasEmptyPlan = doneItems.length === 0 && remItems.length === 0 && defItems.length === 0;
      let doneText = "";
      if (doneItems.length > 0) {
        doneText = doneItems.slice(-2).map((x) => "✓ " + x).join(" · ");
      } else if (isCompleted) {
        doneText = defItems.length > 0
          ? ("Выполненных пунктов нет · отложено с причиной: " + defItems.length)
          : "Выполненных пунктов нет.";
      } else if (!proj.developer_client) {
        doneText = "Автор ещё не подключился к проекту.";
      } else if (hasEmptyPlan) {
        doneText = "Завершённых этапов пока нет.";
      } else {
        doneText = "Пока нет закрытых пунктов карты — первый этап в работе.";
      }

      let remText = "";
      if (remItems.length > 0) {
        remText = remItems.slice(0, 2).map((x) => "○ " + x).join(" · ");
        if (remItems.length > 2) remText += " (и ещё " + (remItems.length - 2) + ")";
      } else if (!isCompleted && hasEmptyPlan) {
        remText = "План этапов ещё не составлен — автор заполнит карту при старте работы.";
      } else if (doneItems.length > 0 && defItems.length > 0) {
        remText = "Оставшихся задач нет · отложено с причиной: " + defItems.length;
      } else if (doneItems.length > 0) {
        remText = "Все пункты карты проекта выполнены ✓";
      } else if (defItems.length > 0) {
        remText = "Оставшихся задач нет · перенесено в отложенные: " + defItems.length;
      } else {
        remText = "Оставшихся задач нет.";
      }
      const activeTotal = doneItems.length + remItems.length;
      const leftLabel = activeTotal > 0
        ? ("Сделано по проекту (" + doneItems.length + " из " + activeTotal + ")")
        : ("Сделано по проекту (" + doneItems.length + ")");
      return {
        leftLabel: leftLabel,
        leftText: doneText,
        rightLabel: "Осталось сделать (" + remItems.length + ")",
        rightText: remText
      };
    }

    function parseProjectStagesLines(raw) {
      return String(raw || "")
        .split("\\n")
        .map((line) => line.trim().split(/\\s+/).filter(Boolean).join(" "))
        .filter(Boolean);
    }

    function buildCreatePayloadAndSig(mode) {
      if (mode === "project") {
        const d = createDrafts.project;
        const title = String(d.title || "").trim();
        const goal = String(d.goal || "").trim();
        const goalSpec = String(d.goalSpec || "").trim();
        const stages = parseProjectStagesLines(d.stages);
        const initMsg = String(d.initialMessage || "").trim();
        const payload = {
          created_by: "operator",
          title: title,
          goal: goal,
          remaining_items: stages
        };
        if (goalSpec) payload.goal_spec = goalSpec;
        if (initMsg) payload.initial_message = initMsg;
        const sig = JSON.stringify({
          mode: "project",
          title: title,
          goal: goal,
          goalSpec: goalSpec,
          stages: stages,
          initMsg: initMsg
        });
        return { valid: Boolean(title && goal), payload: payload, sig: sig };
      }
      const rd = createDrafts.room;
      const rTitle = String(rd.title || "").trim();
      const rSubtask = String(rd.subtask || "").trim();
      const rMsg = String(rd.initialMessage || "").trim();
      const rPayload = {
        created_by: "operator",
        title: rTitle
      };
      if (rSubtask) rPayload.subtask = rSubtask;
      if (rMsg) rPayload.initial_message = rMsg;
      const rSig = JSON.stringify({
        mode: "room",
        title: rTitle,
        subtask: rSubtask,
        initMsg: rMsg
      });
      return { valid: Boolean(rTitle), payload: rPayload, sig: rSig };
    }

    function openCreateForm(mode) {
      const targetMode = mode === "room" ? "room" : "project";
      const targetScreen = targetMode === "room" ? "sessions" : "projects";
      createFormMode = targetMode;
      createFormOpen = true;
      if (currentRouteRoomId() || currentRouteProjectId() || currentOverviewScreen() !== targetScreen) {
        navigateToScreen(targetScreen);
      } else {
        render();
      }
      const targetInputId = createFormMode === "project" ? "createProjTitleInput" : "createRoomTitleInput";
      const inp = document.getElementById(targetInputId);
      if (inp && !inp.disabled) inp.focus();
    }

    async function submitCreateForm(mode) {
      const targetMode = mode === "room" ? "room" : "project";
      if (creatingByMode[targetMode]) return;
      const built = buildCreatePayloadAndSig(targetMode);
      if (!built.valid) return;

      const prevAttempt = pendingCreateAttemptByMode[targetMode];
      const reusedAttempt = Boolean(prevAttempt && prevAttempt.sig === built.sig);
      const reqId = reusedAttempt
        ? prevAttempt.reqId
        : makeClientRequestId();
      if (!reusedAttempt) {
        createLinkTargetByMode[targetMode] = "";
      }
      pendingCreateAttemptByMode[targetMode] = { sig: built.sig, reqId: reqId };
      const sentSig = built.sig;
      creatingByMode[targetMode] = true;
      createErrorByMode[targetMode] = "";
      render();

      const endpoint = targetMode === "project" ? "/api/projects" : "/api/rooms";
      const reqBody = Object.assign({}, built.payload, { request_id: reqId });
      try {
        const resp = await fetch(endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(reqBody)
        });
        if (resp.status === 401) {
          creatingByMode[targetMode] = false;
          const stillOnSameCreateForm = !currentRouteProjectId()
            && !currentRouteRoomId()
            && createFormOpen
            && createFormMode === targetMode;
          if (stillOnSameCreateForm) {
            createErrorByMode[targetMode] = "";
            needsLogin = true;
          } else {
            createErrorByMode[targetMode] = "Для создания нужен вход по токену администратора.";
          }
          render();
          return;
        }
        let data = null;
        let bodyReadFailed = false;
        try {
          data = await resp.json();
        } catch (e) {
          bodyReadFailed = true;
          data = {};
        }
        creatingByMode[targetMode] = false;
        if (!resp.ok) {
          // Keep `pendingCreateAttemptByMode[targetMode]` intact whenever form inputs (`sig`) are unchanged:
          // - On transient/uncertain errors (429, 408, 5xx) after a lost response, retrying replays the same `request_id` without duplicates.
          // - On `409 idempotency_key_mismatch` (e.g. lost 201 across server upgrade), keeping `request_id` blocks accidental duplicate creation on a 3rd click.
          if (resp.status === 409 && Boolean(data && data.code === "idempotency_key_mismatch")) {
            const rawErr = String((data && data.error) || "");
            const idRe = targetMode === "project"
              ? /existing project_id=([A-Za-z0-9_-]+)/
              : /existing room_id=([A-Za-z0-9_-]+)/;
            const idMatch = rawErr.match(idRe);
            const existingId = idMatch ? idMatch[1] : "";
            if (existingId) {
              createLinkTargetByMode[targetMode] = existingId;
              createErrorByMode[targetMode] = targetMode === "project"
                ? ("Предыдущая попытка уже создала проект /p/" + existingId + " (конфликт параметров ключа при повторе). Черновик сохранён: открой /p/" + existingId + " по кнопке ниже и при необходимости обнови goal_spec через progress без повторного создания.")
                : ("Предыдущая попытка уже создала сессию /r/" + existingId + " (конфликт параметров ключа при повторе). Черновик сохранён: открой /r/" + existingId + " по кнопке ниже без повторного создания.");
            } else {
              createErrorByMode[targetMode] = "Предыдущая попытка с этим ключом уже создала объект на сервере (" + (rawErr || "HTTP 409") + "). Проверь список на экране перед созданием нового объекта — черновик сохранён.";
            }
          } else {
            createErrorByMode[targetMode] = (data && data.error) || ("HTTP " + resp.status);
          }
          render();
          return;
        }
        const createdObj = targetMode === "project" ? (data && data.project) : (data && data.room);
        if (bodyReadFailed || !createdObj) {
          createErrorByMode[targetMode] = "Ответ сервера оборвался — нажми ещё раз для безопасного повтора.";
          render();
          return;
        }
        if (targetMode === "project") {
          upsertProjectSummary(createdObj);
        } else {
          upsertRoomSummary(createdObj);
        }

        const sentGoalSpec = targetMode === "project" ? String(built.payload.goal_spec || "").trim() : "";
        const savedGoalSpec = targetMode === "project" ? String(createdObj.goal_spec || "").trim() : "";
        if (targetMode === "project" && sentGoalSpec && !savedGoalSpec) {
          const createdPid = String(createdObj.project_id || "");
          createLinkTargetByMode.project = createdPid;
          createErrorByMode.project = "Проект /p/" + createdPid
            + " уже создан, но сервер старой версии не сохранил формальное описание цели (goal_spec). "
            + "Введённый текст сохранён в форме: 1) скопируй описание цели и обнови сервер, "
            + "2) затем открой /p/" + createdPid + " по кнопке ниже и передай текст автору для сохранения через progress --goal-spec без второго создания.";
          render();
          return;
        }

        createLinkTargetByMode[targetMode] = "";
        const curAttNow = pendingCreateAttemptByMode[targetMode];
        const attemptStillMatches = Boolean(curAttNow && curAttNow.reqId === reqId);
        if (attemptStillMatches) {
          pendingCreateAttemptByMode[targetMode] = null;
        }
        const draftStillMatches = buildCreatePayloadAndSig(targetMode).sig === sentSig;
        if (attemptStillMatches && draftStillMatches) {
          if (targetMode === "project") {
            createDrafts.project = { title: "", goal: "", goalSpec: "", stages: "", initialMessage: "" };
          } else {
            createDrafts.room = { title: "", subtask: "", initialMessage: "" };
          }
          createErrorByMode[targetMode] = "";
        }

        const stillOnOverview = !currentRouteProjectId() && !currentRouteRoomId() && !needsLogin;
        const sameOpenFormAndMode = stillOnOverview && createFormOpen && createFormMode === targetMode;
        if (sameOpenFormAndMode && attemptStillMatches && draftStillMatches) {
          createFormOpen = false;
          if (targetMode === "project") {
            activeProjectDetail = createdObj;
            navigateToProject(createdObj.project_id);
          } else {
            activeRoomDetail = createdObj;
            navigateTo(createdObj.room_id);
          }
          return;
        }
        render();
      } catch (e) {
        creatingByMode[targetMode] = false;
        createErrorByMode[targetMode] = "Ошибка сети — нажми ещё раз для безопасного повтора.";
        render();
      }
    }

    function renderCreatePanel() {
      const mode = createFormMode === "room" ? "room" : "project";
      const isSending = Boolean(creatingByMode[mode]);
      const panel = document.createElement("form");
      panel.id = "overviewCreatePanel";
      panel.className = "create-panel";

      const head = document.createElement("div");
      head.className = "create-panel-head";

      const modeTabs = document.createElement("div");
      modeTabs.className = "create-mode-tabs";

      const tabProj = document.createElement("button");
      tabProj.type = "button";
      tabProj.id = "createModeProjectTab";
      tabProj.className = "create-mode-tab" + (mode === "project" ? " active" : "");
      tabProj.textContent = "Проект (/p/…)";
      tabProj.addEventListener("click", () => {
        openCreateForm("project");
      });

      const tabRoom = document.createElement("button");
      tabRoom.type = "button";
      tabRoom.id = "createModeRoomTab";
      tabRoom.className = "create-mode-tab" + (mode === "room" ? " active" : "");
      tabRoom.textContent = "Разовая сессия (/r/…)";
      tabRoom.addEventListener("click", () => {
        openCreateForm("room");
      });
      modeTabs.append(tabProj, tabRoom);

      const closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.id = "closeCreatePanelBtn";
      closeBtn.className = "composer-collapse-btn";
      closeBtn.style.display = "inline-block";
      closeBtn.textContent = "Закрыть";
      closeBtn.addEventListener("click", () => {
        createFormOpen = false;
        render();
      });
      head.append(modeTabs, closeBtn);

      const desc = document.createElement("div");
      desc.className = "create-mode-desc";
      desc.textContent = mode === "project"
        ? "Многоэтапная работа под одной постоянной ссылкой /p/<id>: карта «Сделано / Осталось» и автоматические связанные сессии ревью по ходу реализации."
        : "Одна отдельная сессия кросс-ревью /r/<id> для быстрой проверки задачи, PR, плана или выводов без проектной карты.";

      const grid = document.createElement("div");
      grid.className = "create-form-grid";

      const submitBtn = document.createElement("button");
      submitBtn.type = "submit";
      submitBtn.id = "submitCreateBtn";
      submitBtn.className = "create-btn-primary";

      function syncCreateSubmitState() {
        const curSending = Boolean(creatingByMode[mode]);
        const built = buildCreatePayloadAndSig(mode);
        submitBtn.disabled = curSending || !built.valid;
        if (curSending) {
          submitBtn.textContent = "Создание...";
        } else {
          submitBtn.textContent = mode === "project" ? "Создать проект" : "Создать сессию";
        }
      }

      function attachSubmitShortcut(el) {
        el.addEventListener("keydown", (ev) => {
          if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter") {
            ev.preventDefault();
            submitCreateForm(mode);
          }
        });
      }

      if (mode === "project") {
        const d = createDrafts.project;

        const fTitle = document.createElement("div");
        fTitle.className = "create-field";
        const lTitle = document.createElement("label");
        lTitle.className = "create-label";
        lTitle.textContent = "Название проекта *";
        const iTitle = document.createElement("input");
        iTitle.type = "text";
        iTitle.id = "createProjTitleInput";
        iTitle.className = "create-input";
        iTitle.placeholder = "Например: Новая система биллинга";
        iTitle.value = d.title;
        iTitle.disabled = isSending;
        iTitle.addEventListener("input", () => {
          if (iTitle.disabled) return;
          createDrafts.project.title = iTitle.value;
          syncCreateSubmitState();
        });
        attachSubmitShortcut(iTitle);
        fTitle.append(lTitle, iTitle);

        const fGoal = document.createElement("div");
        fGoal.className = "create-field";
        const lGoal = document.createElement("label");
        lGoal.className = "create-label";
        lGoal.textContent = "Цель проекта *";
        const iGoal = document.createElement("input");
        iGoal.type = "text";
        iGoal.id = "createProjGoalInput";
        iGoal.className = "create-input";
        iGoal.placeholder = "Какой итоговый результат должен быть достигнут";
        iGoal.value = d.goal;
        iGoal.disabled = isSending;
        iGoal.addEventListener("input", () => {
          if (iGoal.disabled) return;
          createDrafts.project.goal = iGoal.value;
          syncCreateSubmitState();
        });
        attachSubmitShortcut(iGoal);
        fGoal.append(lGoal, iGoal);

        const fGoalSpec = document.createElement("div");
        fGoalSpec.className = "create-field is-full";
        const lGoalSpec = document.createElement("label");
        lGoalSpec.className = "create-label";
        lGoalSpec.textContent = "Формальное описание цели и критерии завершения (Markdown, необязательно)";
        const iGoalSpec = document.createElement("textarea");
        iGoalSpec.id = "createProjGoalSpecInput";
        iGoalSpec.className = "create-textarea";
        iGoalSpec.placeholder = "Что именно должно появиться в итоге, критерии завершения и целевые артефакты (можно оставить пустым — автор предложит их в Сессии № 1)";
        iGoalSpec.value = d.goalSpec || "";
        iGoalSpec.disabled = isSending;
        iGoalSpec.addEventListener("input", () => {
          if (iGoalSpec.disabled) return;
          createDrafts.project.goalSpec = iGoalSpec.value;
          syncCreateSubmitState();
        });
        attachSubmitShortcut(iGoalSpec);
        fGoalSpec.append(lGoalSpec, iGoalSpec);

        const fStages = document.createElement("div");
        fStages.className = "create-field";
        const lStages = document.createElement("label");
        lStages.className = "create-label";
        lStages.textContent = "Стартовые этапы плана (необязательно, по одному в строке)";
        const iStages = document.createElement("textarea");
        iStages.id = "createProjStagesInput";
        iStages.className = "create-textarea";
        iStages.placeholder = "Можно оставить пустым — модель-автор согласует карту «Сделано / Осталось» в Сессии № 1";
        iStages.value = d.stages;
        iStages.disabled = isSending;
        iStages.addEventListener("input", () => {
          if (iStages.disabled) return;
          createDrafts.project.stages = iStages.value;
          syncCreateSubmitState();
        });
        attachSubmitShortcut(iStages);
        fStages.append(lStages, iStages);

        const fMsg = document.createElement("div");
        fMsg.className = "create-field";
        const lMsg = document.createElement("label");
        lMsg.className = "create-label";
        lMsg.textContent = "Вводное сообщение моделям (необязательно)";
        const iMsg = document.createElement("textarea");
        iMsg.id = "createProjMsgInput";
        iMsg.className = "create-textarea";
        iMsg.placeholder = "Общий контекст, ограничения или @author / @reviewer...";
        iMsg.value = d.initialMessage;
        iMsg.disabled = isSending;
        iMsg.addEventListener("input", () => {
          if (iMsg.disabled) return;
          createDrafts.project.initialMessage = iMsg.value;
          syncCreateSubmitState();
        });
        attachSubmitShortcut(iMsg);
        fMsg.append(lMsg, iMsg);

        grid.append(fTitle, fGoal, fGoalSpec, fStages, fMsg);
      } else {
        const rd = createDrafts.room;

        const fTitle = document.createElement("div");
        fTitle.className = "create-field";
        const lTitle = document.createElement("label");
        lTitle.className = "create-label";
        lTitle.textContent = "Название сессии / задачи *";
        const iTitle = document.createElement("input");
        iTitle.type = "text";
        iTitle.id = "createRoomTitleInput";
        iTitle.className = "create-input";
        iTitle.placeholder = "Например: Проверка миграции индексов";
        iTitle.value = rd.title;
        iTitle.disabled = isSending;
        iTitle.addEventListener("input", () => {
          if (iTitle.disabled) return;
          createDrafts.room.title = iTitle.value;
          syncCreateSubmitState();
        });
        attachSubmitShortcut(iTitle);
        fTitle.append(lTitle, iTitle);

        const fSub = document.createElement("div");
        fSub.className = "create-field";
        const lSub = document.createElement("label");
        lSub.className = "create-label";
        lSub.textContent = "Стартовая подзадача (необязательно)";
        const iSub = document.createElement("input");
        iSub.type = "text";
        iSub.id = "createRoomSubtaskInput";
        iSub.className = "create-input";
        iSub.placeholder = "Например: Разбор плана и краевых случаев";
        iSub.value = rd.subtask;
        iSub.disabled = isSending;
        iSub.addEventListener("input", () => {
          if (iSub.disabled) return;
          createDrafts.room.subtask = iSub.value;
          syncCreateSubmitState();
        });
        attachSubmitShortcut(iSub);
        fSub.append(lSub, iSub);

        const fMsg = document.createElement("div");
        fMsg.className = "create-field is-full";
        const lMsg = document.createElement("label");
        lMsg.className = "create-label";
        lMsg.textContent = "Вводное сообщение моделям (необязательно)";
        const iMsg = document.createElement("textarea");
        iMsg.id = "createRoomMsgInput";
        iMsg.className = "create-textarea";
        iMsg.placeholder = "Контекст задачи или вопрос для обеих моделей (@author / @reviewer)...";
        iMsg.value = rd.initialMessage;
        iMsg.disabled = isSending;
        iMsg.addEventListener("input", () => {
          if (iMsg.disabled) return;
          createDrafts.room.initialMessage = iMsg.value;
          syncCreateSubmitState();
        });
        attachSubmitShortcut(iMsg);
        fMsg.append(lMsg, iMsg);

        grid.append(fTitle, fSub, fMsg);
      }

      syncCreateSubmitState();

      const foot = document.createElement("div");
      foot.className = "create-foot";
      const errDiv = document.createElement("div");
      errDiv.id = "createFormError";
      errDiv.className = "composer-err";
      errDiv.textContent = createErrorByMode[mode] || "";

      const actions = document.createElement("div");
      actions.className = "create-foot-actions";
      const existingTargetId = String(createLinkTargetByMode[mode] || "").trim();
      if (existingTargetId) {
        const openExistingBtn = document.createElement("button");
        openExistingBtn.type = "button";
        openExistingBtn.id = "openExistingCreatedObjBtn";
        openExistingBtn.className = "copy-btn";
        openExistingBtn.textContent = mode === "project"
          ? ("Открыть /p/" + existingTargetId + " →")
          : ("Открыть /r/" + existingTargetId + " →");
        openExistingBtn.addEventListener("click", () => {
          createFormOpen = false;
          if (mode === "project") {
            navigateToProject(existingTargetId);
          } else {
            navigateTo(existingTargetId);
          }
        });
        actions.appendChild(openExistingBtn);
      }
      const cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "back-btn";
      cancelBtn.textContent = "Отмена";
      cancelBtn.addEventListener("click", () => {
        createFormOpen = false;
        render();
      });
      actions.append(cancelBtn, submitBtn);
      foot.append(errDiv, actions);

      panel.addEventListener("submit", (ev) => {
        ev.preventDefault();
        submitCreateForm(mode);
      });

      panel.append(head, desc, grid, foot);
      return panel;
    }

    function describeLinkedSessionChip(sess, proj) {
      const rNum = Number(sess.review_number || 1);
      const baseLabel = "Сессия № " + rNum + (sess.is_final_review ? " (финал)" : "");
      const turnsSuffix = " · " + Number(sess.turn_count || 0) + " пер.";
      const fNote = formatFindingsChipSuffix(sess && sess.findings_summary);
      const isLiveInProj = Boolean(
        !proj
        || (
          proj.status !== "completed"
          && proj.phase !== "completed"
          && proj.active_room_id
          && sess.room_id === proj.active_room_id
        )
      ) && sess.ball !== "done";
      if (!isLiveInProj) {
        if (isReviewerApprovedDone(sess)) {
          return {
            cls: "is-done-approved",
            text: baseLabel + " · Одобрено ✓" + turnsSuffix + fNote
          };
        }
        const lt = sess.latest_turn;
        if (sess.ball === "done" && lt && lt.actor === "developer" && lt.action === "done") {
          return {
            cls: "is-done-author",
            text: baseLabel + " · Закрыто автором" + turnsSuffix + fNote
          };
        }
        return {
          cls: "",
          text: baseLabel + " · Закрыта" + turnsSuffix + fNote
        };
      }
      const bInfo = describeBall(sess);
      return {
        cls: bInfo.tone,
        text: baseLabel + " · " + bInfo.badge + turnsSuffix + fNote
      };
    }

    function makeOnboardingInvitesCard(opts) {
      const isProject = Boolean(opts.isProject);
      const fullUrl = opts.fullUrl;
      const devClient = String(opts.developerClient || "").trim();
      const revClient = String(opts.reviewerClient || "").trim();

      const card = document.createElement("div");
      card.id = "onboardingInvitesCard";
      card.className = "onboarding-card";

      const head = document.createElement("div");
      head.className = "onboarding-head";
      const title = document.createElement("h2");
      title.className = "onboarding-title";
      title.textContent = "Подключение чатов моделей";
      const skillUrl = window.location.origin + "/SKILL.md";
      const sub = document.createElement("span");
      sub.className = "onboarding-sub";
      sub.textContent = "Передай готовый запрос в нужный чат (свежий навык: " + skillUrl + ") — блок скроется, когда оба участника подключатся";
      head.append(title, sub);

      const grid = document.createElement("div");
      grid.className = "onboarding-grid";

      let authorPrompt = "";
      if (!isProject) {
        authorPrompt = "Подключись к сессии кросс-ревью как автор (join " + fullUrl + " --role author; актуальный навык: " + skillUrl + ") и отправь решение на проверку по ссылке " + fullUrl;
      } else {
        const pPhase = String(opts.projectPhase || "developing");
        const revCnt = Number(opts.reviewCount || 0);
        const hasOpenReview = pPhase === "in_review" || Boolean(opts.hasOpenReview);
        const isPausedNow = pPhase === "paused" || (Boolean(opts.operatorPaused) && !hasOpenReview);
        if (isPausedNow) {
          authorPrompt = "Подключись к проекту кросс-ревью как автор (join " + fullUrl + " --role author; актуальный навык: " + skillUrl + "): проект на паузе у контрольной точки — запусти listen и дождись возобновления (resume) по постоянной ссылке " + fullUrl;
        } else if (hasOpenReview) {
          authorPrompt = "Подключись к проекту кросс-ревью как автор (join " + fullUrl + " --role author; актуальный навык: " + skillUrl + "): продолжи открытую сессию ревью проекта и автономно веди проект по контрольным точкам по постоянной ссылке " + fullUrl;
        } else if (pPhase === "developing" && revCnt === 0) {
          authorPrompt = "Подключись к проекту кросс-ревью как автор (join " + fullUrl + " --role author; актуальный навык: " + skillUrl + "): сразу открой Сессию № 1 для согласования формальной цели (goal_spec), артефактов и этапов, затем автономно веди проект по контрольным точкам ревью по ссылке " + fullUrl;
        } else {
          authorPrompt = "Подключись к проекту кросс-ревью как автор (join " + fullUrl + " --role author; актуальный навык: " + skillUrl + "): продолжай разработку текущего этапа и на следующей контрольной точке открой связанную сессию ревью по постоянной ссылке " + fullUrl;
        }
      }
      const reviewerPrompt = isProject
        ? ("Подключись к проекту кросс-ревью как ревьюер (join " + fullUrl + " --role reviewer; актуальный навык: " + skillUrl + ") и проверяй постановку цели, артефакты и связанные сессии ревью по постоянной ссылке " + fullUrl)
        : ("Подключись к сессии кросс-ревью как ревьюер (join " + fullUrl + " --role reviewer; актуальный навык: " + skillUrl + ") и слушай переходы по ссылке " + fullUrl);

      const aSlot = document.createElement("div");
      aSlot.className = "onboarding-slot" + (devClient ? " is-connected" : "");
      const aTexts = document.createElement("div");
      const aLab = document.createElement("div");
      aLab.className = "onboarding-role-label";
      aLab.textContent = "1. Чат автора (role: author)";
      const aState = document.createElement("div");
      aState.className = "onboarding-role-state";
      aState.textContent = devClient ? ("✓ Подключён: " + devClient) : "Ожидает подключения автора";
      aTexts.append(aLab, aState);
      const aBtn = document.createElement("button");
      aBtn.type = "button";
      aBtn.id = "copyAuthorInviteBtn";
      aBtn.className = "copy-btn";
      aBtn.textContent = "Копировать запрос автору";
      aBtn.addEventListener("click", () => {
        copyTextToClipboard(authorPrompt, () => {
          aBtn.textContent = "Скопировано ✓";
          setTimeout(() => { aBtn.textContent = "Копировать запрос автору"; }, 1400);
        });
      });
      aSlot.append(aTexts, aBtn);

      const rSlot = document.createElement("div");
      rSlot.className = "onboarding-slot" + (revClient ? " is-connected" : "");
      const rTexts = document.createElement("div");
      const rLab = document.createElement("div");
      rLab.className = "onboarding-role-label";
      rLab.textContent = "2. Чат ревьюера (role: reviewer)";
      const rState = document.createElement("div");
      rState.className = "onboarding-role-state";
      rState.textContent = revClient ? ("✓ Подключён: " + revClient) : "Ожидает подключения ревьюера";
      rTexts.append(rLab, rState);
      const rBtn = document.createElement("button");
      rBtn.type = "button";
      rBtn.id = "copyReviewerInviteBtn";
      rBtn.className = "copy-btn";
      rBtn.textContent = "Копировать запрос ревьюеру";
      rBtn.addEventListener("click", () => {
        copyTextToClipboard(reviewerPrompt, () => {
          rBtn.textContent = "Скопировано ✓";
          setTimeout(() => { rBtn.textContent = "Копировать запрос ревьюеру"; }, 1400);
        });
      });
      rSlot.append(rTexts, rBtn);

      grid.append(aSlot, rSlot);
      card.append(head, grid);
      return card;
    }

    async function loadTelegramStatus() {
      lastTelegramPollMs = Date.now();
      try {
        const resp = await fetch("/api/telegram");
        if (!resp.ok) return;
        const data = await resp.json();
        if (data && typeof data.telegram === "object") {
          const prevJson = JSON.stringify(telegramAdminState);
          telegramAdminState = data.telegram;
          if (JSON.stringify(telegramAdminState) !== prevJson && !currentRouteProjectId() && !currentRouteRoomId()) {
            render();
          }
        }
      } catch (e) {}
    }

    async function submitTelegramBind(chatId, ownerUserId, bindKey) {
      if ((!chatId && !ownerUserId) || bindingTelegramKey) return;
      bindingTelegramKey = bindKey;
      telegramBindError = "";
      render();
      try {
        const resp = await fetch("/api/telegram/bind", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ chat_id: String(chatId), owner_user_id: String(ownerUserId) })
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          telegramBindError = (data && data.error) ? String(data.error) : ("HTTP " + resp.status);
        } else if (data && data.telegram) {
          telegramAdminState = data.telegram;
        }
      } catch (e) {
        telegramBindError = "ошибка сети при подтверждении привязки";
      } finally {
        bindingTelegramKey = "";
        render();
      }
    }

    function buildTelegramPairingBanner() {
      const tg = telegramAdminState;
      if (!tg || !tg.enabled) return null;
      if (tg.configured === false) {
        const errCard = document.createElement("div");
        errCard.id = "telegramPairingBanner";
        errCard.className = "onboarding-card";
        errCard.style.marginBottom = "14px";
        const h = document.createElement("h3");
        h.className = "onboarding-title";
        h.textContent = "Telegram-бот: проверь /etc/cross-review/telegram.conf";
        const sub = document.createElement("div");
        sub.className = "onboarding-sub";
        sub.textContent = tg.error || "Конфигурация бота содержит ошибку.";
        errCard.append(h, sub);
        return errCard;
      }
      const fullyBound = Boolean(tg.chat_locked && tg.owner_user_id);
      if (fullyBound && tg.has_config_chat) return null;

      const confirmingOwnerOnly = Boolean(tg.chat_locked && tg.chat_id && !tg.owner_user_id);
      const card = document.createElement(fullyBound ? "details" : "div");
      card.id = fullyBound ? "telegramPairingSwitcher" : "telegramPairingBanner";
      card.className = "onboarding-card";
      card.style.marginBottom = "14px";
      if (fullyBound) {
        const sumEl = document.createElement("summary");
        sumEl.className = "onboarding-role-state";
        sumEl.style.cursor = "pointer";
        sumEl.textContent = "Telegram подключён (табло: " + tg.chat_id + ") · сменить чат публикации";
        card.appendChild(sumEl);
      }

      const head = document.createElement("div");
      head.className = "onboarding-head";
      if (fullyBound) head.style.marginTop = "10px";
      const title = document.createElement("h3");
      title.className = "onboarding-title";
      title.textContent = fullyBound
        ? "Перенести живое табло в другой канал или чат"
        : (tg.chat_locked
          ? "Подтверди свой аккаунт в Telegram для ответов с телефона"
          : "Подключи Telegram-чат для живого табло и ответов с телефона");
      const refreshBtn = document.createElement("button");
      refreshBtn.type = "button";
      refreshBtn.className = "copy-btn";
      refreshBtn.textContent = "Проверить сообщения боту";
      refreshBtn.addEventListener("click", () => loadTelegramStatus());
      head.append(title, refreshBtn);
      card.appendChild(head);

      const sub = document.createElement("div");
      sub.className = "onboarding-sub";
      sub.style.marginBottom = "10px";
      const bindCmd = "/bind " + String(tg.pair_code || "");
      sub.textContent = fullyBound
        ? ("Текущее табло: " + tg.chat_id + " (владелец ответов: " + tg.owner_user_id + "). Чтобы явно перенести табло в другой канал или группу, отправь туда " + bindCmd + " либо выбери чат ниже.")
        : (tg.chat_locked
          ? ("Канал/чат для табло уже задан (" + tg.chat_id + "). Напиши боту в личку команду " + bindCmd + " или подтверди свой аккаунт кнопкой ниже.")
          : ("Отправь боту в личку, группу или канал одноразовую команду " + bindCmd + " — либо напиши боту любое сообщение и подтверди чат кнопкой ниже."));
      card.appendChild(sub);

      const cmdSlot = document.createElement("div");
      cmdSlot.className = "onboarding-slot";
      const cmdLeft = document.createElement("div");
      const cmdLbl = document.createElement("div");
      cmdLbl.className = "onboarding-role-label";
      cmdLbl.textContent = "Одноразовая команда привязки: " + bindCmd;
      const cmdHint = document.createElement("div");
      cmdHint.className = "onboarding-role-state";
      cmdHint.textContent = fullyBound
        ? "Изменение прав бота в сторонних группах не меняет адресата без явного выбора или /bind."
        : (tg.chat_locked
          ? "Табло уже публикуется в выбранный канал; подтверди личный аккаунт, чтобы отвечать на вопросы с телефона."
          : "Никакие данные проектов не отправляются в Telegram до выбора чата.");
      cmdLeft.append(cmdLbl, cmdHint);
      const copyCmdBtn = document.createElement("button");
      copyCmdBtn.type = "button";
      copyCmdBtn.id = "copyTelegramBindCmdBtn";
      copyCmdBtn.className = "copy-btn";
      copyCmdBtn.textContent = "Копировать " + bindCmd;
      copyCmdBtn.addEventListener("click", () => {
        copyTextToClipboard(bindCmd, () => {
          copyCmdBtn.textContent = "Скопировано";
          setTimeout(() => { copyCmdBtn.textContent = "Копировать " + bindCmd; }, 1600);
        });
      });
      cmdSlot.append(cmdLeft, copyCmdBtn);
      card.appendChild(cmdSlot);

      const cands = Array.isArray(tg.pending_candidates) ? tg.pending_candidates : [];
      cands.forEach((cand, idx) => {
        if (!cand || !cand.chat_id) return;
        if (fullyBound && String(cand.chat_id) === String(tg.chat_id)) return;
        if (confirmingOwnerOnly && !cand.from_user_id) return;
        const slot = document.createElement("div");
        slot.className = "onboarding-slot";
        slot.style.marginTop = "8px";
        const info = document.createElement("div");
        const cTitle = document.createElement("div");
        cTitle.className = "onboarding-role-label";
        const typeLbl = cand.chat_type ? (" [" + cand.chat_type + "]") : "";
        cTitle.textContent = (cand.chat_title || cand.chat_id) + typeLbl + " · chat_id " + cand.chat_id;
        const cSub = document.createElement("div");
        cSub.className = "onboarding-role-state";
        const targetChatId = confirmingOwnerOnly ? tg.chat_id : cand.chat_id;
        const targetOwnerId = tg.owner_user_id || cand.from_user_id || "";
        cSub.textContent = targetOwnerId
          ? ("Отправитель (владелец ответов): " + (cand.from_label || targetOwnerId))
          : "Анонимный пост канала без user_id — после выбора канала подтверди владельца командой /bind в личке бота.";
        info.append(cTitle, cSub);
        slot.appendChild(info);
        if (targetChatId || targetOwnerId) {
          const bKey = targetChatId + ":" + targetOwnerId + ":" + idx;
          const bindBtn = document.createElement("button");
          bindBtn.type = "button";
          bindBtn.className = "create-btn-primary";
          bindBtn.disabled = Boolean(bindingTelegramKey);
          bindBtn.textContent = bindingTelegramKey === bKey
            ? "Привязываем..."
            : (fullyBound
              ? "Перенести табло сюда"
              : (confirmingOwnerOnly
                ? "Подтвердить владельца"
                : (targetOwnerId ? "Подтвердить привязку" : "Выбрать канал для табло")));
          bindBtn.addEventListener("click", () => submitTelegramBind(targetChatId, targetOwnerId, bKey));
          slot.appendChild(bindBtn);
        }
        card.appendChild(slot);
      });

      if (telegramBindError) {
        const errEl = document.createElement("div");
        errEl.className = "onboarding-sub";
        errEl.style.color = "#ff7b72";
        errEl.style.marginTop = "8px";
        errEl.textContent = telegramBindError;
        card.appendChild(errEl);
      }
      return card;
    }

    function renderOverview(root) {
      const screen = currentOverviewScreen();
      const curFilter = overviewFilterByScreen[screen] || "active";
      const linkedRoomsByProject = new Map();
      rooms.forEach((r) => {
        if (!r || !r.project_id) return;
        const arr = linkedRoomsByProject.get(r.project_id) || [];
        arr.push(r);
        linkedRoomsByProject.set(r.project_id, arr);
      });
      projects.forEach((p) => {
        if (!p || !p.project_id) return;
        const arr = linkedRoomsByProject.get(p.project_id) || [];
        [p.active_room, p.latest_room].concat(p.reviews || []).forEach((cand) => {
          if (cand && cand.room_id && !arr.some((x) => x.room_id === cand.room_id)) {
            arr.push(cand);
          }
        });
        arr.sort(
          (a, b) => (Number(b.review_number || 0) - Number(a.review_number || 0)) || ((b.created_at || 0) - (a.created_at || 0))
        );
        if (arr.length > 0) linkedRoomsByProject.set(p.project_id, arr);
      });

      const isProjCompleted = (p) => p.status === "completed" || p.phase === "completed";
      const standaloneRooms = rooms.filter((r) => !r.project_id);
      const activeRooms = standaloneRooms.filter((r) => r.ball !== "done");
      const doneRooms = standaloneRooms.filter((r) => r.ball === "done");
      const activeProjects = projects.filter((p) => !isProjCompleted(p));
      const doneProjects = projects.filter((p) => isProjCompleted(p));
      const doneProjectsCount = doneProjects.length;
      const doneRoomsCount = doneRooms.length;

      const pausedRoomsCount = activeRooms.filter((r) => resolveRoomActivityState(r) === "waiting_operator").length;
      const pausedProjCount = activeProjects.filter((p) => resolveProjectActivityState(p) === "waiting_operator").length;
      const checkpointPausedProjs = activeProjects.filter((p) => resolveProjectActivityState(p) === "paused").length;

      const inProgressRooms = activeRooms.filter((r) => resolveRoomActivityState(r) === "working").length;
      const inProgressProjs = activeProjects.filter((p) => resolveProjectActivityState(p) === "working").length;
      const waitingPickupRooms = activeRooms.filter((r) => {
        const st = resolveRoomActivityState(r);
        return st === "waiting_pickup" || st === "waiting_operator_pickup";
      }).length;
      const waitingPickupProjs = activeProjects.filter((p) => {
        const st = resolveProjectActivityState(p);
        return st === "waiting_pickup" || st === "waiting_operator_pickup";
      }).length;
      const listeningIdleProjs = activeProjects.filter((p) => resolveProjectActivityState(p) === "listening_idle").length;
      const stalledRoomsCount = activeRooms.filter((r) => resolveRoomActivityState(r) === "stalled").length;
      const stalledProjsCount = activeProjects.filter((p) => resolveProjectActivityState(p) === "stalled").length;

      const tgBanner = buildTelegramPairingBanner();
      if (tgBanner) {
        root.appendChild(tgBanner);
      }

      const screenBar = document.createElement("div");
      screenBar.id = "overviewScreenSwitcher";
      screenBar.className = "screen-switcher";

      const scrProjBtn = document.createElement("button");
      scrProjBtn.type = "button";
      scrProjBtn.id = "screenProjectsBtn";
      scrProjBtn.className = "screen-switch-btn" + (screen === "projects" ? " active" : "");
      const scrProjLbl = document.createElement("span");
      scrProjLbl.textContent = "Проекты";
      const scrProjCnt = document.createElement("span");
      scrProjCnt.className = "screen-switch-count";
      scrProjCnt.textContent = activeProjects.length + "/" + projects.length;
      scrProjBtn.append(scrProjLbl, scrProjCnt);
      scrProjBtn.addEventListener("click", () => navigateToScreen("projects"));

      const scrSessBtn = document.createElement("button");
      scrSessBtn.type = "button";
      scrSessBtn.id = "screenSessionsBtn";
      scrSessBtn.className = "screen-switch-btn" + (screen === "sessions" ? " active" : "");
      const scrSessLbl = document.createElement("span");
      scrSessLbl.textContent = "Разовые сессии";
      const scrSessCnt = document.createElement("span");
      scrSessCnt.className = "screen-switch-count";
      scrSessCnt.textContent = activeRooms.length + "/" + standaloneRooms.length;
      scrSessBtn.append(scrSessLbl, scrSessCnt);
      scrSessBtn.addEventListener("click", () => navigateToScreen("sessions"));

      screenBar.append(scrProjBtn, scrSessBtn);
      root.appendChild(screenBar);

      const isProjectsScreen = screen === "projects";
      const screenActiveCount = isProjectsScreen ? activeProjects.length : activeRooms.length;
      const screenDoneCount = isProjectsScreen ? doneProjectsCount : doneRoomsCount;
      const screenTotalCount = isProjectsScreen ? projects.length : standaloneRooms.length;
      const screenPausedCount = isProjectsScreen ? pausedProjCount : pausedRoomsCount;
      const screenInProgressCount = isProjectsScreen ? inProgressProjs : inProgressRooms;
      const screenWaitingCount = isProjectsScreen ? waitingPickupProjs : waitingPickupRooms;
      const screenStalledCount = isProjectsScreen ? stalledProjsCount : stalledRoomsCount;

      const head = document.createElement("div");
      head.className = "section-head";
      const h1 = document.createElement("h1");
      h1.className = "section-title";
      if (isProjectsScreen) {
        h1.textContent = curFilter === "active"
          ? "Активные проекты"
          : (curFilter === "done" ? "Завершённые проекты" : "Все проекты");
      } else {
        h1.textContent = curFilter === "active"
          ? "Активные разовые сессии"
          : (curFilter === "done" ? "Завершённые разовые сессии" : "Все разовые сессии");
      }

      const headRight = document.createElement("div");
      headRight.className = "section-head-right";

      if (screenActiveCount > 0) {
        const stats = document.createElement("div");
        stats.className = "overview-stats";
        if (screenPausedCount > 0) {
          const pAlert = document.createElement("span");
          pAlert.className = "stat-pill is-alert";
          pAlert.textContent = "Нужен ответ человека: " + screenPausedCount;
          stats.appendChild(pAlert);
        }
        if (screenStalledCount > 0) {
          const pStall = document.createElement("span");
          pStall.className = "stat-pill is-alert";
          pStall.textContent = "Замерло: " + screenStalledCount;
          stats.appendChild(pStall);
        }
        if (isProjectsScreen && checkpointPausedProjs > 0) {
          const pHold = document.createElement("span");
          pHold.className = "stat-pill";
          pHold.textContent = "На паузе: " + checkpointPausedProjs;
          stats.appendChild(pHold);
        }
        const pWork = document.createElement("span");
        pWork.className = "stat-pill";
        let workStatLabel = "В работе: " + screenInProgressCount + " · ожидает подхвата: " + screenWaitingCount;
        if (isProjectsScreen && listeningIdleProjs > 0) {
          workStatLabel += " · ждёт события: " + listeningIdleProjs;
        }
        pWork.textContent = workStatLabel;
        stats.appendChild(pWork);
        headRight.appendChild(stats);
      }

      const createGroup = document.createElement("div");
      createGroup.className = "create-trigger-group";
      if (isProjectsScreen) {
        const newProjBtn = document.createElement("button");
        newProjBtn.type = "button";
        newProjBtn.id = "openCreateProjectBtn";
        newProjBtn.className = "create-btn-primary";
        newProjBtn.textContent = "+ Новый проект";
        newProjBtn.addEventListener("click", () => openCreateForm("project"));
        createGroup.appendChild(newProjBtn);
      } else {
        const newRoomBtn = document.createElement("button");
        newRoomBtn.type = "button";
        newRoomBtn.id = "openCreateRoomBtn";
        newRoomBtn.className = "create-btn-primary";
        newRoomBtn.textContent = "+ Разовая сессия";
        newRoomBtn.addEventListener("click", () => openCreateForm("room"));
        createGroup.appendChild(newRoomBtn);
      }
      headRight.appendChild(createGroup);

      const filterBar = document.createElement("div");
      filterBar.className = "filter-tabs";
      const btnActive = document.createElement("button");
      btnActive.type = "button";
      btnActive.id = "filterActiveBtn";
      btnActive.className = "filter-tab" + (curFilter === "active" ? " active" : "");
      btnActive.textContent = "Только активные (" + screenActiveCount + ")";
      btnActive.addEventListener("click", () => {
        overviewFilterByScreen[screen] = "active";
        render();
      });

      const btnDone = document.createElement("button");
      btnDone.type = "button";
      btnDone.id = "filterDoneBtn";
      btnDone.className = "filter-tab" + (curFilter === "done" ? " active" : "");
      btnDone.textContent = "Только завершённые (" + screenDoneCount + ")";
      btnDone.addEventListener("click", () => {
        overviewFilterByScreen[screen] = "done";
        render();
      });

      const btnAll = document.createElement("button");
      btnAll.type = "button";
      btnAll.id = "filterAllBtn";
      btnAll.className = "filter-tab" + (curFilter === "all" ? " active" : "");
      btnAll.textContent = "Все (" + screenTotalCount + ")";
      btnAll.addEventListener("click", () => {
        overviewFilterByScreen[screen] = "all";
        render();
      });
      filterBar.append(btnActive, btnDone, btnAll);
      headRight.appendChild(filterBar);

      head.append(h1, headRight);
      root.appendChild(head);

      if (createFormOpen) {
        root.appendChild(renderCreatePanel());
      }

      if (isProjectsScreen) {
        const visibleProjects = sortProjects(
          curFilter === "active"
            ? activeProjects
            : (curFilter === "done" ? doneProjects : projects)
        );
        const projZone = document.createElement("section");
        projZone.id = "overviewProjectsZone";
        projZone.className = "overview-zone";
        const projZoneHead = document.createElement("div");
        projZoneHead.className = "zone-head";
        const projTitleWrap = document.createElement("div");
        projTitleWrap.className = "zone-title-wrap";
        const projH2 = document.createElement("h2");
        projH2.className = "zone-title";
        projH2.textContent = "Проекты";
        const projCountPill = document.createElement("span");
        projCountPill.className = "zone-count-pill";
        projCountPill.textContent = curFilter === "active"
          ? ("активных: " + activeProjects.length + (doneProjectsCount > 0 ? (" · завершено: " + doneProjectsCount) : ""))
          : (curFilter === "done"
            ? ("завершено: " + doneProjectsCount + (activeProjects.length > 0 ? (" · активных: " + activeProjects.length) : ""))
            : ("всего: " + projects.length));
        projTitleWrap.append(projH2, projCountPill);
        projZoneHead.appendChild(projTitleWrap);
        projZone.appendChild(projZoneHead);

        if (visibleProjects.length === 0) {
          const emptyProj = document.createElement("div");
          emptyProj.className = "zone-empty-card";
          const msg = document.createElement("span");
          if (curFilter === "done") {
            msg.textContent = activeProjects.length > 0
              ? ("Завершённых проектов пока нет (активных: " + activeProjects.length + ").")
              : "Завершённых проектов пока нет.";
          } else if (projects.length === 0) {
            msg.textContent = "Проектов пока нет. Заведи проект для многоэтапной разработки с картой «Сделано / Осталось» и автоматическими связанными сессиями ревью.";
          } else {
            msg.textContent = "Активных проектов сейчас нет (завершённых: " + doneProjectsCount + ").";
          }
          const actWrap = document.createElement("div");
          actWrap.className = "zone-empty-actions";
          if (projects.length > 0 && curFilter === "active") {
            const showDoneP = document.createElement("button");
            showDoneP.type = "button";
            showDoneP.className = "copy-btn";
            showDoneP.textContent = "Показать завершённые (" + doneProjectsCount + ")";
            showDoneP.addEventListener("click", () => {
              overviewFilterByScreen.projects = "done";
              render();
            });
            actWrap.appendChild(showDoneP);
          } else if (activeProjects.length > 0 && curFilter === "done") {
            const showActiveP = document.createElement("button");
            showActiveP.type = "button";
            showActiveP.className = "copy-btn";
            showActiveP.textContent = "Показать активные (" + activeProjects.length + ")";
            showActiveP.addEventListener("click", () => {
              overviewFilterByScreen.projects = "active";
              render();
            });
            actWrap.appendChild(showActiveP);
          }
          if (standaloneRooms.length > 0) {
            const goSessBtn = document.createElement("button");
            goSessBtn.type = "button";
            goSessBtn.className = "copy-btn";
            goSessBtn.textContent = "К разовым сессиям (" + standaloneRooms.length + ") →";
            goSessBtn.addEventListener("click", () => navigateToScreen("sessions"));
            actWrap.appendChild(goSessBtn);
          }
          if (curFilter !== "done") {
            const addProjInline = document.createElement("button");
            addProjInline.type = "button";
            addProjInline.className = "create-btn-primary";
            addProjInline.textContent = "+ Завести проект";
            addProjInline.addEventListener("click", () => openCreateForm("project"));
            actWrap.appendChild(addProjInline);
          }
          emptyProj.append(msg, actWrap);
          projZone.appendChild(emptyProj);
        } else {
          const projList = document.createElement("div");
          projList.className = "room-list";
          visibleProjects.forEach((proj) => {
            const info = describeProjectStatus(proj);
            const sum = describeProjectOverviewSummary(proj);
            const ar = proj.active_room;
            const linkedSessions = linkedRoomsByProject.get(proj.project_id) || [];

            const card = document.createElement("div");
            card.id = "projectCard_" + proj.project_id;
            card.className = "room-card" + (info.tone === "tone-op" && proj.status !== "completed" ? " is-op" : "");
            card.addEventListener("click", () => navigateToProject(proj.project_id));

            const top = document.createElement("div");
            top.className = "room-top";

            const titleWrap = document.createElement("div");
            titleWrap.className = "room-title-wrap";
            const title = document.createElement("h3");
            title.className = "room-title";
            populateProjectHeadingNode(title, proj, true);
            const meta = document.createElement("div");
            meta.className = "room-meta";
            makeRoleBadgesNodes(proj, {
              effectiveBall: ar ? ar.ball : null,
              phase: proj.phase,
              cliAuthorConnected: Boolean(proj.cli_author_connected),
              cliReviewerConnected: Boolean(proj.cli_reviewer_connected)
            }).forEach((b) => meta.appendChild(b));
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
            if (proj.status === "completed") {
              bTime.textContent = "(сессий: " + proj.review_count + ")";
            } else {
              bTime.classList.add("js-elapsed");
              bTime.dataset.since = String(info.since || "");
              bTime.textContent = "(" + formatDuration(info.since) + ")";
            }
            badge.append(dot, bText, bTime);
            top.append(titleWrap, badge);

            const summaryNode = hasStructuredRoadmap(proj)
              ? makeOverviewRoadmapBox(proj)
              : makeSummaryGrid(sum.leftLabel, sum.leftText, sum.rightLabel, sum.rightText);
            card.append(top, summaryNode);

            const linkedBox = document.createElement("div");
            linkedBox.className = "linked-sessions-box";
            const linkedHead = document.createElement("div");
            linkedHead.className = "linked-sessions-head";
            linkedHead.textContent = "Связанные сессии кросс-ревью (" + linkedSessions.length + ")";
            linkedBox.appendChild(linkedHead);

            if (linkedSessions.length === 0) {
              const linkedEmpty = document.createElement("div");
              linkedEmpty.className = "linked-sessions-empty";
              linkedEmpty.textContent = proj.status === "completed"
                ? "Проект завершён без открытия сессий ревью."
                : ((proj.phase === "paused" || proj.operator_paused)
                  ? "Сессий пока нет — проект на паузе; после нажатия «Продолжить» автор откроет Сессию № 1."
                  : "Сессий пока нет — при подключении автор сразу откроет Сессию № 1 для согласования цели, артефактов и плана этапов.");
              linkedBox.appendChild(linkedEmpty);
            } else {
              const chipsRow = document.createElement("div");
              chipsRow.className = "linked-sessions-list";
              linkedSessions.forEach((sess) => {
                const chipMeta = describeLinkedSessionChip(sess, proj);
                const chipBtn = document.createElement("button");
                chipBtn.type = "button";
                chipBtn.id = "linkedSessionChip_" + proj.project_id + "_" + (sess.review_number || sess.room_id);
                chipBtn.className = "linked-session-chip" + (chipMeta.cls ? (" " + chipMeta.cls) : "");
                const sDot = document.createElement("span");
                sDot.className = "linked-session-dot";
                const sTxt = document.createElement("span");
                sTxt.textContent = chipMeta.text;
                chipBtn.append(sDot, sTxt);
                chipBtn.addEventListener("click", (ev) => {
                  if (ev && typeof ev.stopPropagation === "function") {
                    ev.stopPropagation();
                  }
                  navigateToProject(proj.project_id, sess.room_id);
                });
                chipsRow.appendChild(chipBtn);
              });
              linkedBox.appendChild(chipsRow);
            }
            card.appendChild(linkedBox);

            const latestOp = proj.latest_operator_message;
            if (latestOp) {
              const isTimeoutMsg = latestOp.kind === "opponent_timeout";
              const arTimedOut = Boolean(ar && ar.opponent_timed_out);
              if (!isTimeoutMsg || arTimedOut) {
                const opStrip = document.createElement("div");
                opStrip.className = "op-note-strip" + (isTimeoutMsg ? " is-timeout-strip" : "");
                opStrip.textContent = (isTimeoutMsg ? "Автопроверка: " : "Твоё сообщение в проект: ") + String(latestOp.text || "").replace(/\\s+/g, " ");
                card.appendChild(opStrip);
              }
            }

            const foot = document.createElement("div");
            foot.className = "room-foot";
            const fLeft = document.createElement("span");
            const artsList = Array.isArray(proj.artifacts) ? proj.artifacts : [];
            const artsReadyCnt = artsList.filter((a) => a && (a.status === "ready" || a.status === "verified")).length;
            const artsVerCnt = artsList.filter((a) => a && a.status === "verified").length;
            const artsMeta = artsList.length > 0
              ? (" · артефакты: " + artsReadyCnt + "/" + artsList.length + " готово" + (artsVerCnt > 0 ? (" (" + artsVerCnt + " пров.)") : ""))
              : "";
            fLeft.textContent = "Обновлено в " + formatClock(proj.updated_at) + " · связанных сессий: " + proj.review_count + artsMeta;

            const fRightWrap = document.createElement("div");
            fRightWrap.className = "room-foot-right";
            if (proj.status !== "completed" && proj.phase !== "completed") {
              const cardPauseErr = pauseErrorByProject.get(proj.project_id) || "";
              if (cardPauseErr) {
                const pErrSpan = document.createElement("span");
                pErrSpan.id = "overviewPauseError_" + proj.project_id;
                pErrSpan.className = "composer-err";
                pErrSpan.textContent = cardPauseErr;
                fRightWrap.appendChild(pErrSpan);
              }
              const pBtn = document.createElement("button");
              pBtn.type = "button";
              pBtn.id = "overviewPauseBtn_" + proj.project_id;
              pBtn.className = "copy-btn";
              const isBusyP = togglingPauseProjectIds.has(proj.project_id);
              pBtn.disabled = isBusyP;
              pBtn.textContent = isBusyP
                ? "Обновление..."
                : (proj.operator_paused ? "▶ Продолжить" : "⏸ Пауза");
              pBtn.addEventListener("click", (ev) => {
                if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
                toggleProjectPause(proj.project_id, !proj.operator_paused, { includeReasonDraft: false });
              });
              fRightWrap.appendChild(pBtn);
            }
            const fRight = document.createElement("span");
            fRight.className = "drill-link";
            fRight.textContent = "Открыть проект →";
            fRightWrap.appendChild(fRight);
            foot.append(fLeft, fRightWrap);

            card.appendChild(foot);
            projList.appendChild(card);
          });
          projZone.appendChild(projList);
        }
        root.appendChild(projZone);
        return;
      }

      // Screen 2 (/sessions): Standalone Cross-Review Sessions (/r/<id> with project_id == null)
      const visibleRooms = sortRooms(
        curFilter === "active"
          ? activeRooms
          : (curFilter === "done" ? doneRooms : standaloneRooms)
      );
      const sessZone = document.createElement("section");
      sessZone.id = "overviewSessionsZone";
      sessZone.className = "overview-zone";
      const sessZoneHead = document.createElement("div");
      sessZoneHead.className = "zone-head";
      const sessTitleWrap = document.createElement("div");
      sessTitleWrap.className = "zone-title-wrap";
      const sessH2 = document.createElement("h2");
      sessH2.className = "zone-title";
      sessH2.textContent = "Разовые сессии";
      const sessCountPill = document.createElement("span");
      sessCountPill.className = "zone-count-pill";
      sessCountPill.textContent = curFilter === "active"
        ? ("активных: " + activeRooms.length + (doneRoomsCount > 0 ? (" · завершено: " + doneRoomsCount) : ""))
        : (curFilter === "done"
          ? ("завершено: " + doneRoomsCount + (activeRooms.length > 0 ? (" · активных: " + activeRooms.length) : ""))
          : ("всего: " + standaloneRooms.length));
      sessTitleWrap.append(sessH2, sessCountPill);
      sessZoneHead.appendChild(sessTitleWrap);
      sessZone.appendChild(sessZoneHead);

      if (visibleRooms.length === 0) {
        const emptySess = document.createElement("div");
        emptySess.className = "zone-empty-card";
        const sMsg = document.createElement("span");
        if (curFilter === "done") {
          sMsg.textContent = activeRooms.length > 0
            ? ("Завершённых разовых сессий пока нет (активных: " + activeRooms.length + ").")
            : "Завершённых разовых сессий пока нет.";
        } else if (standaloneRooms.length === 0) {
          sMsg.textContent = "Разовых сессий пока нет. Заведи разовую сессию для быстрой проверки задачи, плана или PR.";
        } else {
          sMsg.textContent = "Активных разовых сессий сейчас нет (завершённых: " + doneRoomsCount + ").";
        }
        const sActWrap = document.createElement("div");
        sActWrap.className = "zone-empty-actions";
        if (standaloneRooms.length > 0 && curFilter === "active") {
          const showDoneR = document.createElement("button");
          showDoneR.type = "button";
          showDoneR.className = "copy-btn";
          showDoneR.textContent = "Показать завершённые (" + doneRoomsCount + ")";
          showDoneR.addEventListener("click", () => {
            overviewFilterByScreen.sessions = "done";
            render();
          });
          sActWrap.appendChild(showDoneR);
        } else if (activeRooms.length > 0 && curFilter === "done") {
          const showActiveR = document.createElement("button");
          showActiveR.type = "button";
          showActiveR.className = "copy-btn";
          showActiveR.textContent = "Показать активные (" + activeRooms.length + ")";
          showActiveR.addEventListener("click", () => {
            overviewFilterByScreen.sessions = "active";
            render();
          });
          sActWrap.appendChild(showActiveR);
        }
        if (projects.length > 0) {
          const goProjBtn = document.createElement("button");
          goProjBtn.type = "button";
          goProjBtn.className = "copy-btn";
          goProjBtn.textContent = "К проектам (" + projects.length + ") →";
          goProjBtn.addEventListener("click", () => navigateToScreen("projects"));
          sActWrap.appendChild(goProjBtn);
        }
        if (curFilter !== "done") {
          const addRoomInline = document.createElement("button");
          addRoomInline.type = "button";
          addRoomInline.className = "create-btn-primary";
          addRoomInline.textContent = "+ Завести разовую сессию";
          addRoomInline.addEventListener("click", () => openCreateForm("room"));
          sActWrap.appendChild(addRoomInline);
        }
        emptySess.append(sMsg, sActWrap);
        sessZone.appendChild(emptySess);
      } else {
        const list = document.createElement("div");
        list.className = "room-list";
        visibleRooms.forEach((room) => {
          const info = describeBall(room);
          const sum = describeOverviewSummary(room);

          const card = document.createElement("div");
          card.id = "roomCard_" + room.room_id;
          card.className = "room-card" + (info.tone === "tone-op" && room.ball !== "done" ? " is-op" : "");
          card.addEventListener("click", () => navigateTo(room.room_id));

          const top = document.createElement("div");
          top.className = "room-top";

          const titleWrap = document.createElement("div");
          titleWrap.className = "room-title-wrap";
          const title = document.createElement("h3");
          title.className = "room-title";
          populateChatHeadingNode(title, room);
          const meta = document.createElement("div");
          meta.className = "room-meta";
          makeRoleBadgesNodes(room).forEach((b) => meta.appendChild(b));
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
            const isTimeoutMsg = latestOp.kind === "opponent_timeout";
            if (!isTimeoutMsg || room.opponent_timed_out) {
              const opStrip = document.createElement("div");
              opStrip.className = "op-note-strip" + (isTimeoutMsg ? " is-timeout-strip" : "");
              opStrip.textContent = (isTimeoutMsg ? "Автопроверка: " : "Твоё сообщение моделям: ") + String(latestOp.text || "").replace(/\\s+/g, " ");
              card.appendChild(opStrip);
            }
          }

          const foot = document.createElement("div");
          foot.className = "room-foot";
          const fLeft = document.createElement("span");
          const roomFindingsFoot = formatFindingsChipSuffix(room.findings_summary);
          fLeft.textContent = "Обновлено в " + formatClock(room.updated_at) + " · переходов: " + room.turn_count + roomFindingsFoot;
          const fRight = document.createElement("span");
          fRight.className = "drill-link";
          fRight.textContent = "Открыть переписку →";
          foot.append(fLeft, fRight);

          card.appendChild(foot);
          list.appendChild(card);
        });
        sessZone.appendChild(list);
      }
      root.appendChild(sessZone);
    }

    function renderRoom(root, roomId) {
      activeMentionRefreshFn = null;
      const room = mergeRoomForDetailView(roomId);

      const backRow = document.createElement("div");
      backRow.className = "back-row";

      const backLeft = document.createElement("div");
      backLeft.className = "back-left";

      const backBtn = document.createElement("button");
      backBtn.type = "button";
      backBtn.className = "back-btn";
      if (room && room.project_id) {
        backBtn.textContent = "← К проекту";
        backBtn.addEventListener("click", () => navigateToProject(room.project_id, room.room_id));
      } else {
        backBtn.textContent = "← К разовым сессиям";
        backBtn.addEventListener("click", () => navigateToScreen("sessions"));
      }
      backLeft.appendChild(backBtn);

      if (room) {
        const opTotal = (room.operator_messages || []).filter((m) => m.kind !== "opponent_timeout").length;
        const statsTag = document.createElement("span");
        statsTag.className = "stat-pill";
        statsTag.textContent = "Переходов: " + room.turn_count + (opTotal > 0 ? (" · сообщений оператора: " + opTotal) : "");
        backLeft.appendChild(statsTag);
      }

      const fullUrl = window.location.origin + "/r/" + roomId;
      const linkBox = document.createElement("div");
      linkBox.className = "link-box";
      const urlSpan = document.createElement("span");
      urlSpan.className = "mono link-url";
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
      backRow.append(backLeft, linkBox);
      root.appendChild(backRow);

      if (activeRoomMissing) {
        const missing = document.createElement("div");
        missing.className = "empty-card";
        missing.textContent = "Чат с кодом «" + roomId + "» не найден.";
        root.appendChild(missing);
        return;
      }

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

      const isDone = room.ball === "done";
      const curDraft = draftMessages.get(room.room_id) || "";
      const isSending = sendingMessageRooms.has(room.room_id);
      const curErr = messageErrorByRoom.get(room.room_id) || "";
      const hasClosedUnsent = Boolean(isDone && (curDraft.trim() || isSending || curErr));
      const showSideCol = !isDone || hasClosedUnsent;

      const workspace = document.createElement("div");
      workspace.className = "room-workspace" + (!showSideCol ? " is-done" : "");
      const headerArea = document.createElement("div");
      headerArea.className = "room-header-area";
      const feedArea = document.createElement("div");
      feedArea.className = "room-feed-area";
      const sideCol = document.createElement("aside");
      sideCol.className = "room-side-col";

      const info = describeBall(room);
      const headerCard = document.createElement("div");
      headerCard.className = "room-header-card";

      const h1 = document.createElement("h1");
      h1.className = "room-header-title";
      populateChatHeadingNode(h1, room);

      const banner = document.createElement("div");
      banner.className = "banner-now " + info.tone;

      const bLeft = document.createElement("div");
      bLeft.className = "banner-left";
      const bDot = document.createElement("span");
      bDot.className = "ball-chip-dot" + (info.hollowDot ? " is-hollow" : "");
      const bTexts = document.createElement("div");
      const bTitle = document.createElement("div");
      bTitle.className = "banner-title ball-chip-who";
      bTitle.textContent = info.bannerTitle || info.badge;
      bTexts.appendChild(bTitle);
      if (info.hint) {
        const bHint = document.createElement("div");
        bHint.className = "banner-hint ball-chip-who";
        bHint.textContent = info.hint;
        bTexts.appendChild(bHint);
      }
      bLeft.append(bDot, bTexts);

      const bRight = document.createElement("span");
      bRight.className = "mono ball-chip-who banner-timer";
      if (isDone) {
        bRight.textContent = "переходов: " + room.turn_count;
      } else {
        bRight.classList.add("js-elapsed");
        bRight.dataset.bare = "1";
        bRight.dataset.since = String(info.since || "");
        bRight.textContent = formatDuration(info.since);
      }

      banner.append(bLeft, bRight);
      headerCard.append(h1, banner);
      const roomVerStrip = makeRoomVersionStrip(room);
      if (roomVerStrip) {
        headerCard.appendChild(roomVerStrip);
      }
      headerArea.appendChild(headerCard);
      const isLinkedProjectRoom = Boolean(room.project_id);
      const projForRoom = isLinkedProjectRoom ? mergeProjectForDetailView(room.project_id) : null;
      const inviteDev = room.developer_client || (projForRoom && projForRoom.developer_client) || "";
      const inviteRev = room.reviewer_client || (projForRoom && projForRoom.reviewer_client) || "";
      const inviteUrl = isLinkedProjectRoom
        ? (window.location.origin + "/p/" + room.project_id)
        : fullUrl;
      if (!isDone && (!inviteDev || !inviteRev)) {
        const linkedHasOpenRev = isLinkedProjectRoom && (
          room.ball !== "done"
          || Boolean(projForRoom && projForRoom.active_room && projForRoom.active_room.ball !== "done")
        );
        headerArea.appendChild(makeOnboardingInvitesCard({
          isProject: isLinkedProjectRoom,
          fullUrl: inviteUrl,
          developerClient: inviteDev,
          reviewerClient: inviteRev,
          projectPhase: projForRoom ? projForRoom.phase : (isLinkedProjectRoom ? "in_review" : ""),
          reviewCount: projForRoom ? Number(projForRoom.review_count || 0) : (isLinkedProjectRoom ? Number(room.review_number || 1) : 0),
          operatorPaused: Boolean(projForRoom && projForRoom.operator_paused),
          hasOpenReview: linkedHasOpenRev
        }));
      }
      const roomFindingsBox = makeRoomFindingsBox(room);
      if (roomFindingsBox) {
        headerArea.appendChild(roomFindingsBox);
      }

      if (historyLoadError) {
        const warn = document.createElement("div");
        warn.className = "history-warn";
        warn.textContent = "Не удалось догрузить полную историю переходов (" + historyLoadError + "). Показана актуальная сводка из потока событий.";
        warn.style.marginTop = "14px";
        warn.style.marginBottom = "0";
        headerArea.appendChild(warn);
      }

      if (!isDone) {
        if (expandedComposerRooms.has(room.room_id) || Boolean(curDraft) || isSending || Boolean(curErr)) {
          sideCol.classList.add("is-composer-expanded");
        }

        const collapsedBar = document.createElement("div");
        collapsedBar.className = "composer-collapsed-bar";
        const openBtn = document.createElement("button");
        openBtn.type = "button";
        openBtn.id = "openComposerBtn";
        openBtn.className = "composer-open-btn";
        openBtn.textContent = "Написать сообщение";
        const collapsedHint = document.createElement("span");
        collapsedHint.className = "composer-collapsed-hint";
        collapsedHint.textContent = "Общая мысль или @адресат для модели";
        collapsedBar.append(openBtn, collapsedHint);
        sideCol.appendChild(collapsedBar);

        const comp = document.createElement("form");
        comp.className = "composer-card";

        const compHead = document.createElement("div");
        compHead.className = "composer-head";
        const compTitle = document.createElement("h2");
        compTitle.className = "composer-title";
        compTitle.textContent = "Написать сообщение в комнату";
        const collapseBtn = document.createElement("button");
        collapseBtn.type = "button";
        collapseBtn.id = "collapseComposerBtn";
        collapseBtn.className = "composer-collapse-btn";
        collapseBtn.textContent = "Свернуть";
        compHead.append(compTitle, collapseBtn);

        const compHint = document.createElement("div");
        compHint.className = "composer-hint";
        compHint.style.marginBottom = "8px";
        if (room.ball === "operator_dev") {
          compHint.textContent = "Набери @ для выбора адресата · для снятия паузы также ответь в чате " + (room.developer_client || "Автора");
        } else if (room.ball === "operator_rev") {
          compHint.textContent = "Набери @ для выбора адресата · для снятия паузы также ответь в чате " + (room.reviewer_client || "Ревьюера");
        } else {
          compHint.textContent = "Набери @ для автоподстановки · без прочтения твоего сообщения закрыть комнату нельзя";
        }

        const mentionOptions = getMentionOptions(room);
        const quickRow = document.createElement("div");
        quickRow.className = "mention-chips";

        const inputWrap = document.createElement("div");
        inputWrap.className = "composer-input-wrap";

        const ta = document.createElement("textarea");
        ta.id = "operatorMsgInput";
        ta.className = "composer-textarea";
        ta.placeholder = "Мысль для обеих моделей или @адресат... (⌘/Ctrl + Enter — отправить)";
        ta.value = curDraft;
        ta.disabled = isSending;

        openBtn.addEventListener("click", () => {
          expandedComposerRooms.add(room.room_id);
          sideCol.classList.add("is-composer-expanded");
          if (!ta.disabled && !sendingMessageRooms.has(room.room_id)) {
            ta.focus();
          }
        });
        collapseBtn.addEventListener("click", () => {
          if (!ta.value.trim() && !sendingMessageRooms.has(room.room_id) && !messageErrorByRoom.get(room.room_id)) {
            expandedComposerRooms.delete(room.room_id);
            sideCol.classList.remove("is-composer-expanded");
          }
        });
        ta.addEventListener("focus", () => {
          expandedComposerRooms.add(room.room_id);
          sideCol.classList.add("is-composer-expanded");
        });

        const menu = document.createElement("div");
        menu.id = "mentionAutocompleteMenu";
        menu.className = "mention-menu hidden";
        inputWrap.append(ta, menu);

        const compFoot = document.createElement("div");
        compFoot.className = "composer-foot";
        const leftFoot = document.createElement("div");
        const targetTag = document.createElement("div");
        targetTag.id = "composerTargetTag";
        targetTag.className = "composer-target-tag";
        const compErr = document.createElement("div");
        compErr.className = "composer-err";
        compErr.textContent = messageErrorByRoom.get(room.room_id) || "";
        leftFoot.append(targetTag, compErr);

        const sendBtn = document.createElement("button");
        sendBtn.type = "submit";
        sendBtn.className = "composer-btn";

        function describeTargetFooter(targetRole) {
          const devLabel = room.developer_client || "Автор";
          const revLabel = room.reviewer_client || "Ревьюер";
          if (targetRole === "author") {
            return { tag: "Адресат: Автор (" + devLabel + ")", btn: "Отправить автору" };
          }
          if (targetRole === "reviewer") {
            return { tag: "Адресат: Ревьюер (" + revLabel + ")", btn: "Отправить ревьюеру" };
          }
          return { tag: "Адресат: обе модели", btn: "Отправить обоим" };
        }

        function syncComposerTargetAndButton() {
          const currentlySending = sendingMessageRooms.has(room.room_id);
          const pendingNow = pendingMessageReqIds.get(room.room_id);
          const trimmedNow = ta.value.trim();
          const tRole = (pendingNow && pendingNow.text === trimmedNow)
            ? pendingNow.targetRole
            : inferDraftTargetRole(room, ta.value);
          const labels = describeTargetFooter(tRole);
          targetTag.textContent = labels.tag;
          sendBtn.textContent = currentlySending ? "Отправка..." : labels.btn;
          sendBtn.disabled = currentlySending || !trimmedNow;
        }

        let currentMatches = [];
        let currentTokenRange = null;

        function applyMentionOption(opt) {
          if (!opt || ta.disabled || sendingMessageRooms.has(room.room_id)) return;
          const val = ta.value;
          const insertText = "@" + opt.handle + " ";
          if (currentTokenRange) {
            const nextVal = val.slice(0, currentTokenRange.start) + insertText + val.slice(currentTokenRange.end);
            const nextPos = currentTokenRange.start + insertText.length;
            ta.value = nextVal;
            draftMessages.set(room.room_id, nextVal);
            ta.focus();
            if (typeof ta.setSelectionRange === "function") {
              try { ta.setSelectionRange(nextPos, nextPos); } catch (e) {}
            }
          } else {
            const prefix = (val && !/\\s$/.test(val)) ? (val + " ") : val;
            const nextVal = prefix + insertText;
            ta.value = nextVal;
            draftMessages.set(room.room_id, nextVal);
            ta.focus();
            if (typeof ta.setSelectionRange === "function") {
              try { ta.setSelectionRange(nextVal.length, nextVal.length); } catch (e) {}
            }
          }
          currentMatches = [];
          currentTokenRange = null;
          menu.replaceChildren();
          menu.classList.add("hidden");
          const prevP = pendingMessageReqIds.get(room.room_id);
          if (prevP && prevP.text !== ta.value.trim()) {
            pendingMessageReqIds.delete(room.room_id);
          }
          syncComposerTargetAndButton();
        }

        function refreshMentionMenu() {
          const tok = findActiveMentionToken(ta.value, ta.selectionStart);
          if (!tok || ta.disabled || sendingMessageRooms.has(room.room_id)) {
            currentMatches = [];
            currentTokenRange = null;
            menu.replaceChildren();
            menu.classList.add("hidden");
            return;
          }
          const matches = mentionOptions.filter((opt) => (
            !tok.query ||
            opt.handle.toLowerCase().startsWith(tok.query) ||
            opt.search.includes(tok.query)
          ));
          if (matches.length === 0) {
            currentMatches = [];
            currentTokenRange = null;
            menu.replaceChildren();
            menu.classList.add("hidden");
            return;
          }
          currentMatches = matches;
          currentTokenRange = tok;
          if (mentionMenuIndex >= matches.length) mentionMenuIndex = 0;

          menu.replaceChildren();
          matches.forEach((opt, idx) => {
            const item = document.createElement("button");
            item.type = "button";
            item.className = "mention-option" + (idx === mentionMenuIndex ? " active" : "");
            const leftSpan = document.createElement("span");
            leftSpan.className = "mention-opt-handle mono";
            leftSpan.textContent = opt.label;
            const rightSpan = document.createElement("span");
            rightSpan.className = "role-pill " + opt.pillClass;
            rightSpan.textContent = opt.desc;
            item.append(leftSpan, rightSpan);
            item.addEventListener("mousedown", (ev) => {
              ev.preventDefault();
              applyMentionOption(opt);
            });
            item.addEventListener("click", (ev) => {
              ev.preventDefault();
              applyMentionOption(opt);
            });
            menu.appendChild(item);
          });
          menu.classList.remove("hidden");
        }

        mentionOptions.forEach((opt) => {
          const chip = document.createElement("button");
          chip.type = "button";
          chip.className = "mention-chip-btn";
          chip.disabled = isSending;
          chip.textContent = opt.label + " (" + opt.desc.split(" · ")[0] + ")";
          chip.addEventListener("click", () => {
            if (ta.disabled || sendingMessageRooms.has(room.room_id)) return;
            currentTokenRange = null;
            applyMentionOption(opt);
          });
          quickRow.appendChild(chip);
        });

        syncComposerTargetAndButton();

        ta.addEventListener("input", () => {
          if (ta.disabled || sendingMessageRooms.has(room.room_id)) return;
          draftMessages.set(room.room_id, ta.value);
          const prevP = pendingMessageReqIds.get(room.room_id);
          if (prevP && prevP.text !== ta.value.trim()) {
            pendingMessageReqIds.delete(room.room_id);
          }
          mentionMenuIndex = 0;
          syncComposerTargetAndButton();
          refreshMentionMenu();
        });
        ta.addEventListener("click", () => refreshMentionMenu());
        ta.addEventListener("keydown", (ev) => {
          if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter") {
            ev.preventDefault();
            submitOperatorMessage(room.room_id);
            return;
          }
          if (currentMatches.length > 0) {
            if (ev.key === "ArrowDown") {
              ev.preventDefault();
              mentionMenuIndex = (mentionMenuIndex + 1) % currentMatches.length;
              refreshMentionMenu();
              return;
            }
            if (ev.key === "ArrowUp") {
              ev.preventDefault();
              mentionMenuIndex = (mentionMenuIndex + currentMatches.length - 1) % currentMatches.length;
              refreshMentionMenu();
              return;
            }
            if (ev.key === "Tab" || ev.key === "Enter") {
              ev.preventDefault();
              applyMentionOption(currentMatches[mentionMenuIndex] || currentMatches[0]);
              return;
            }
            if (ev.key === "Escape") {
              ev.preventDefault();
              currentMatches = [];
              currentTokenRange = null;
              menu.replaceChildren();
              menu.classList.add("hidden");
              return;
            }
          }
        });
        comp.addEventListener("submit", (ev) => {
          ev.preventDefault();
          submitOperatorMessage(room.room_id);
        });

        compFoot.append(leftFoot, sendBtn);
        comp.append(compHead, compHint, quickRow, inputWrap, compFoot);
        activeMentionRefreshFn = refreshMentionMenu;
        sideCol.appendChild(comp);
      } else if (hasClosedUnsent) {
        sideCol.classList.add("is-composer-expanded");
        const closedCard = document.createElement("div");
        closedCard.className = "composer-card is-closed-unsent";

        const compHead = document.createElement("div");
        compHead.className = "composer-head";
        const compTitle = document.createElement("h2");
        compTitle.className = "composer-title";
        compTitle.textContent = isSending ? "Проверка доставки сообщения..." : "Неотправленный текст";
        compHead.appendChild(compTitle);

        if (!isSending) {
          const dismissBtn = document.createElement("button");
          dismissBtn.type = "button";
          dismissBtn.id = "dismissUnsentDraftBtn";
          dismissBtn.className = "composer-collapse-btn";
          dismissBtn.style.display = "inline-block";
          dismissBtn.textContent = "Скрыть";
          dismissBtn.addEventListener("click", () => {
            draftMessages.delete(room.room_id);
            messageErrorByRoom.delete(room.room_id);
            pendingMessageReqIds.delete(room.room_id);
            expandedComposerRooms.delete(room.room_id);
            render();
          });
          compHead.appendChild(dismissBtn);
        }

        const notice = document.createElement("div");
        notice.className = "closed-unsent-notice";
        notice.textContent = curErr || (
          isSending
            ? "Комната закрыта во время отправки — ожидаю ответ сервера..."
            : "Комната закрыта. Сообщение не отправлено."
        );

        const ta = document.createElement("textarea");
        ta.id = "operatorMsgInput";
        ta.className = "composer-textarea";
        ta.value = curDraft;
        ta.readOnly = true;

        closedCard.append(compHead, notice, ta);

        if (curDraft.trim()) {
          const foot = document.createElement("div");
          foot.className = "composer-foot";
          const hint = document.createElement("span");
          hint.className = "composer-target-tag";
          hint.textContent = "Текст доступен для выделения и копирования";
          const copyDraftBtn = document.createElement("button");
          copyDraftBtn.type = "button";
          copyDraftBtn.id = "copyUnsentDraftBtn";
          copyDraftBtn.className = "copy-btn";
          copyDraftBtn.textContent = "Копировать текст";
          copyDraftBtn.addEventListener("click", () => {
            copyTextToClipboard(curDraft, () => {
              copyDraftBtn.textContent = "Скопировано ✓";
              setTimeout(() => { copyDraftBtn.textContent = "Копировать текст"; }, 1400);
            });
          });
          foot.append(hint, copyDraftBtn);
          closedCard.appendChild(foot);
        }

        sideCol.appendChild(closedCard);
      }

      const turns = room.turns || [];
      const opMsgs = room.operator_messages || [];
      const detailTurns = turns.filter((t) => Boolean(t.details));

      function isEveryDetailOpen() {
        return detailTurns.length > 0 && detailTurns.every((t) => openDetailsKeys.has(room.room_id + ":" + t.seq));
      }

      const secHead = document.createElement("div");
      secHead.className = "section-head";
      const secTitle = document.createElement("h2");
      secTitle.className = "section-title";
      secTitle.style.fontSize = "15px";
      secTitle.textContent = "Переходы мяча и твои сообщения";

      const secRight = document.createElement("div");
      secRight.className = "section-head-right";
      const secSub = document.createElement("span");
      secSub.className = "section-sub";
      secSub.textContent = "Свежие записи сверху";
      secRight.appendChild(secSub);

      let toggleAllBtn = null;
      function syncToggleAllLabel() {
        if (toggleAllBtn) {
          toggleAllBtn.textContent = isEveryDetailOpen() ? "Свернуть все детали" : "Развернуть все детали";
        }
      }

      if (detailTurns.length > 0) {
        toggleAllBtn = document.createElement("button");
        toggleAllBtn.type = "button";
        toggleAllBtn.id = "toggleAllDetailsBtn";
        toggleAllBtn.className = "copy-btn";
        syncToggleAllLabel();
        toggleAllBtn.addEventListener("click", () => {
          const collapseNow = isEveryDetailOpen();
          detailTurns.forEach((t) => {
            const k = room.room_id + ":" + t.seq;
            if (collapseNow) openDetailsKeys.delete(k);
            else openDetailsKeys.add(k);
          });
          render();
        });
        secRight.appendChild(toggleAllBtn);
      }

      secHead.append(secTitle, secRight);
      feedArea.appendChild(secHead);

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
        feedArea.appendChild(waitCard);
        if (!showSideCol) workspace.append(headerArea, feedArea);
        else workspace.append(headerArea, sideCol, feedArea);
        root.appendChild(workspace);
        return;
      }

      const timeline = document.createElement("div");
      timeline.className = "timeline";

      entries.forEach((entry) => {
        if (entry.kind === "operator_msg") {
          const m = entry.msg;
          const isTimeoutNotice = m.kind === "opponent_timeout";
          const tRole = m.target_role || inferDraftTargetRole(room, m.text);
          const card = document.createElement("div");
          card.className = isTimeoutNotice ? "turn-card turn-op" : "turn-card turn-user-msg";

          const head = document.createElement("div");
          head.className = "turn-head";

          const who = document.createElement("div");
          who.className = "turn-who";
          const authorSpan = document.createElement("span");
          const pill = document.createElement("span");
          if (isTimeoutNotice) {
            if (tRole === "author") {
              authorSpan.textContent = "Сервер → Автору (" + (room.developer_client || "Автор") + ")";
            } else if (tRole === "reviewer") {
              authorSpan.textContent = "Сервер → Ревьюеру (" + (room.reviewer_client || "Ревьюер") + ")";
            } else {
              authorSpan.textContent = "Сервер → Обеим моделям";
            }
            pill.className = "role-pill role-op";
            pill.textContent = "Тайм-аут ожидания";
          } else if (tRole === "author") {
            authorSpan.textContent = (m.author_name || "Оператор") + " → Автору (" + (room.developer_client || "Автор") + ")";
            pill.className = "role-pill role-dev";
            pill.textContent = "Сообщение автору #" + m.id;
          } else if (tRole === "reviewer") {
            authorSpan.textContent = (m.author_name || "Оператор") + " → Ревьюеру (" + (room.reviewer_client || "Ревьюер") + ")";
            pill.className = "role-pill role-rev";
            pill.textContent = "Сообщение ревьюеру #" + m.id;
          } else {
            authorSpan.textContent = (m.author_name || "Оператор") + " → Обеим моделям";
            pill.className = "role-pill role-user-msg";
            pill.textContent = "Общее сообщение #" + m.id;
          }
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
        card.appendChild(head);
        const turnVerBar = makeTurnVersionMetaNode(t);
        if (turnVerBar) card.appendChild(turnVerBar);
        const turnQBox = makeTurnQuestionMetaNode(t);
        if (turnQBox) card.appendChild(turnQBox);
        card.appendChild(grid);

        if (t.details) {
          const detKey = room.room_id + ":" + t.seq;
          const det = document.createElement("details");
          det.className = "raw-msg";
          if (openDetailsKeys.has(detKey)) det.open = true;
          det.addEventListener("toggle", () => {
            if (det.open) openDetailsKeys.add(detKey);
            else openDetailsKeys.delete(detKey);
            syncToggleAllLabel();
          });
          const sum = document.createElement("summary");
          sum.textContent = "Техническое сообщение для модели";
          const rawBody = document.createElement("div");
          rawBody.className = "raw-body";
          renderStructuredDetails(rawBody, t.details);
          det.append(sum, rawBody);
          card.appendChild(det);
        }

        timeline.appendChild(card);
      });

      feedArea.appendChild(timeline);
      if (!showSideCol) workspace.append(headerArea, feedArea);
      else workspace.append(headerArea, sideCol, feedArea);
      root.appendChild(workspace);
    }

    function makeRmPill(text, toneCls) {
      const span = document.createElement("span");
      span.className = "rm-pill" + (toneCls ? (" " + toneCls) : "");
      span.textContent = text;
      return span;
    }

    function makeOverviewRoadmapBox(proj) {
      const rm = normalizeProjectRoadmapView(proj);
      const sum = rm.summary;
      const activeTotal = Math.max(0, sum.steps_total - sum.steps_deferred);

      const box = document.createElement("div");
      box.id = "overviewRoadmapBox_" + proj.project_id;
      box.className = "home-roadmap-box";

      const head = document.createElement("div");
      head.className = "home-roadmap-head";
      const hLeft = document.createElement("span");
      hLeft.className = "home-roadmap-head-title";
      hLeft.textContent = "Цели по результатам: " + sum.outcomes_done + " из " + sum.outcomes_total + " достигнуто";
      const hRight = document.createElement("span");
      hRight.textContent = "Шагов готово: " + sum.steps_done + " из " + activeTotal
        + " (" + sum.progress_pct + "%)"
        + (sum.steps_deferred > 0 ? (" · отложено: " + sum.steps_deferred) : "");
      head.append(hLeft, hRight);
      box.appendChild(head);

      const segGrid = document.createElement("div");
      segGrid.id = "overviewOutcomes_" + proj.project_id;
      segGrid.className = "milestone-segmented";
      rm.outcomes.forEach((o) => {
        const seg = document.createElement("div");
        let cls = "seg-item";
        let icon = "○";
        let sub = o.done_steps + " / " + o.active_steps + " (" + o.progress_pct + "%)";
        if (o.status === "done") {
          cls += " is-done";
          icon = "✓";
          sub = o.done_steps + " / " + o.active_steps + " · достигнута ✓";
        } else if (o.status === "awaiting_artifact") {
          icon = "⏳";
          sub = o.done_steps + " / " + o.active_steps + " · ждёт артефакта";
        } else if (o.status === "in_progress") {
          cls += " is-in-progress";
          icon = "▶";
          const parts = [o.done_steps + " / " + o.active_steps + " (" + o.progress_pct + "%)"];
          if (o.in_progress_steps > 0) parts.push(o.in_progress_steps + " в работе");
          if (o.ready_steps > 0) parts.push("+" + o.ready_steps + " паралл.");
          sub = parts.join(" · ");
        } else if (o.status === "ready") {
          cls += " is-ready";
          icon = "⇉";
          sub = o.done_steps + " / " + o.active_steps + " · " + o.ready_steps + " параллельно";
        } else if (o.status === "sketch") {
          cls += " is-sketch";
          icon = "✎";
          sub = o.done_steps + " / " + o.active_steps + " · набросок (" + o.sketch_total_steps + ")";
        } else if (o.status === "deferred") {
          cls += " is-deferred";
          icon = "—";
          sub = "отложена (0%)";
        } else {
          icon = "⏳";
          sub = o.done_steps + " / " + o.active_steps + " · ждёт условий"
            + (o.sketch_total_steps > 0 ? (" · набросков: " + o.sketch_total_steps) : "");
        }
        seg.className = cls;
        const sTop = document.createElement("div");
        sTop.className = "seg-top";
        sTop.textContent = icon + " " + o.index + ". " + o.title;
        const sSub = document.createElement("div");
        sSub.className = "seg-sub";
        sSub.textContent = sub;
        seg.append(sTop, sSub);
        segGrid.appendChild(seg);
      });
      box.appendChild(segGrid);

      const foot = document.createElement("div");
      foot.className = "home-roadmap-foot";
      const nowWrap = document.createElement("span");
      nowWrap.className = "home-roadmap-now";

      const inProgSteps = rm.steps.filter((s) => s.effective_status === "in_progress");
      const readySteps = rm.steps.filter((s) => s.effective_status === "ready");
      const sketchSteps = rm.steps.filter((s) => s.effective_status === "sketch");
      const blockedSteps = rm.steps.filter((s) => s.effective_status === "blocked");

      function setNowLabel(prefix, stepObj, extraCount) {
        const pSpan = document.createElement("span");
        pSpan.textContent = prefix;
        const stSpan = document.createElement("span");
        stSpan.className = "home-roadmap-now-strong";
        stSpan.textContent = "#" + padStepNum(stepObj.index) + " " + stepObj.title;
        nowWrap.append(pSpan, stSpan);
        if (extraCount > 0) {
          const tail = document.createElement("span");
          tail.textContent = " (и ещё " + extraCount + ")";
          nowWrap.appendChild(tail);
        }
      }

      if (inProgSteps.length > 0) {
        setNowLabel("Сейчас в работе: ", inProgSteps[0], inProgSteps.length - 1);
      } else if (readySteps.length > 0) {
        setNowLabel("Готов к старту: ", readySteps[0], readySteps.length - 1);
      } else if (activeTotal > 0 && sum.steps_done === activeTotal) {
        nowWrap.textContent = "Все активные шаги проекта выполнены ✓";
      } else if (sketchSteps.length > 0) {
        setNowLabel("Ждёт уточнения (sketch): ", sketchSteps[0], sketchSteps.length - 1);
      } else if (blockedSteps.length > 0) {
        setNowLabel("Ждёт условий: ", blockedSteps[0], blockedSteps.length - 1);
      } else {
        nowWrap.textContent = "Активных шагов нет (перенесены в отложенные)";
      }
      foot.appendChild(nowWrap);

      const waitingCnt = sum.steps_blocked + sum.steps_sketch;
      if (sum.steps_ready > 0) {
        foot.appendChild(makeRmPill("⇉ Параллельно доступно: " + sum.steps_ready, "is-parallel"));
      } else if (waitingCnt > 0) {
        foot.appendChild(makeRmPill("⏳ Ждут условий: " + waitingCnt, "is-blocked"));
      } else if (sum.outcomes_done > 0) {
        foot.appendChild(makeRmPill("✓ Вехи закрыты: " + sum.outcomes_done + "/" + sum.outcomes_total, "is-done"));
      }
      box.appendChild(foot);
      return box;
    }

    function makeRoadmapStepCard(proj, s, stepByKey, outcomeByKey) {
      const outObj = outcomeByKey.get(s.outcome_key) || null;
      const outLabel = outObj ? ("Цель " + outObj.index + ": " + outObj.title) : s.outcome_key;
      const trackLabel = s.track ? (outLabel + " · " + s.track) : outLabel;
      const devName = proj.developer_client || "Автора";

      const article = document.createElement("article");
      article.id = "stepCard_" + proj.project_id + "_" + s.key;
      let cardCls = "step-card";
      let statePill = null;
      if (s.effective_status === "done") {
        cardCls += " is-done";
        statePill = makeRmPill("✓ Выполнено и проверено", "is-done");
      } else if (s.effective_status === "in_progress") {
        cardCls += " is-in-progress";
        statePill = makeRmPill("▶ В работе у " + devName, "is-focus");
      } else if (s.effective_status === "ready") {
        cardCls += " is-ready";
        statePill = makeRmPill("⇉ Можно параллельно сейчас", "is-parallel");
      } else if (s.effective_status === "deferred") {
        cardCls += " is-deferred";
        statePill = makeRmPill("Отложено", "is-deferred");
      } else if (s.detail === "sketch") {
        cardCls += " is-sketch";
        statePill = makeRmPill(
          s.effective_status === "sketch"
            ? "✎ Набросок — уточнить перед стартом"
            : "✎ Набросок · ждёт условий",
          "is-sketch"
        );
      } else {
        cardCls += " is-blocked";
        statePill = makeRmPill("⏳ Ждёт условий", "is-blocked");
      }
      article.className = cardCls;

      const head = document.createElement("div");
      head.className = "step-head";

      const headLeft = document.createElement("div");
      headLeft.className = "step-head-left";
      const idSpan = document.createElement("span");
      idSpan.className = "step-id mono";
      idSpan.textContent = "#" + padStepNum(s.index) + " · " + s.key;
      const titleSpan = document.createElement("span");
      titleSpan.className = "step-title";
      titleSpan.textContent = s.title;
      const trackSpan = document.createElement("span");
      trackSpan.className = "track-tag";
      trackSpan.textContent = trackLabel;
      headLeft.append(idSpan, titleSpan, trackSpan, statePill);

      const depsRow = document.createElement("div");
      depsRow.className = "step-deps-row";
      const unmetStepSet = new Set(s.unmet_step_keys);
      const defBlockerSet = new Set(s.deferred_blocker_keys);
      const unmetArtSet = new Set(s.unmet_artifact_keys);
      const extArtSet = new Set(s.external_artifact_keys);

      function stepRefLabel(k) {
        const target = stepByKey.get(k);
        return target ? ("#" + padStepNum(target.index) + " " + k) : k;
      }

      s.depends_on.forEach((dk) => {
        const chip = document.createElement("span");
        if (!unmetStepSet.has(dk)) {
          chip.className = "dep-chip is-met";
          chip.textContent = "✓ после " + stepRefLabel(dk);
        } else if (defBlockerSet.has(dk)) {
          chip.className = "dep-chip is-wait";
          chip.textContent = "⛔ отложен " + stepRefLabel(dk);
        } else {
          chip.className = "dep-chip is-wait";
          chip.textContent = "⏳ ждёт " + stepRefLabel(dk);
        }
        depsRow.appendChild(chip);
      });

      s.requires_artifacts.forEach((ak) => {
        const chip = document.createElement("span");
        const extSuffix = extArtSet.has(ak) ? " · внешний" : "";
        if (!unmetArtSet.has(ak)) {
          chip.className = "dep-chip is-met";
          chip.textContent = "✓ 📄 " + ak + extSuffix;
        } else {
          chip.className = "dep-chip is-wait";
          chip.textContent = "⏳ ждёт 📄 " + ak + extSuffix;
        }
        depsRow.appendChild(chip);
      });

      s.produces_artifacts.forEach((ak) => {
        const chip = document.createElement("span");
        chip.className = "dep-chip is-art";
        chip.textContent = "→ выпускает 📄 " + ak;
        depsRow.appendChild(chip);
      });

      if (s.unlocks_step_keys.length > 0 && s.produces_artifacts.length === 0) {
        const chip = document.createElement("span");
        chip.className = "dep-chip";
        const labels = s.unlocks_step_keys.map((uk) => {
          const target = stepByKey.get(uk);
          const lbl = stepRefLabel(uk);
          const reqTotal = target ? (target.depends_on.length + target.requires_artifacts.length) : 1;
          const directlyUnlocks = Boolean(
            target
            && reqTotal === 1
            && target.status !== "deferred"
            && target.detail !== "sketch"
          );
          return directlyUnlocks ? ("разблокирует " + lbl) : ("условие для " + lbl);
        });
        chip.textContent = labels.join(", ");
        depsRow.appendChild(chip);
      }

      head.append(headLeft, depsRow);
      article.appendChild(head);

      const vcGrid = document.createElement("div");
      vcGrid.className = "value-check-grid";

      const valBox = document.createElement("div");
      valBox.className = "vc-box";
      const valLab = document.createElement("div");
      valLab.className = "vc-label";
      const valLabTxt = document.createElement("span");
      valLabTxt.textContent = "Ценность для проекта (зачем делаем)";
      valLab.appendChild(valLabTxt);
      const valBody = document.createElement("div");
      valBody.className = "vc-text";
      valBody.textContent = s.value;
      valBox.append(valLab, valBody);

      const rightBox = document.createElement("div");
      const rightLab = document.createElement("div");
      rightLab.className = "vc-label";
      const rightLabLeft = document.createElement("span");
      const rightLabRight = document.createElement("span");
      const rightBody = document.createElement("div");
      rightBody.className = "vc-text";

      if (s.effective_status === "done") {
        rightBox.className = "vc-box is-evidence";
        rightLabLeft.textContent = "Фактический результат проверки";
        rightLabRight.textContent = "Зафиксировано";
        rightBody.textContent = s.evidence || s.check;
        rightLab.append(rightLabLeft, rightLabRight);
        rightBox.append(rightLab, rightBody);
        if (s.evidence && s.check) {
          const subChk = document.createElement("div");
          subChk.className = "vc-subcheck";
          subChk.textContent = "Критерий оценки: " + s.check;
          rightBox.appendChild(subChk);
        }
      } else if (s.effective_status === "deferred") {
        rightBox.className = "vc-box is-defer-reason";
        rightLabLeft.textContent = "Причина переноса шага";
        rightLabRight.textContent = "Отложено";
        rightBody.textContent = s.defer_reason;
        rightLab.append(rightLabLeft, rightLabRight);
        rightBox.append(rightLab, rightBody);
        if (s.check) {
          const subChk = document.createElement("div");
          subChk.className = "vc-subcheck";
          subChk.textContent = "Критерий оценки: " + s.check;
          rightBox.appendChild(subChk);
        }
      } else {
        rightBox.className = "vc-box is-check";
        rightLabLeft.textContent = "Что можно оценить по итогам шага";
        rightLabRight.textContent = s.detail === "sketch" ? "Ориентир вехи" : "Для валидации";
        rightBody.textContent = s.check;
        rightLab.append(rightLabLeft, rightLabRight);
        rightBox.append(rightLab, rightBody);
      }

      vcGrid.append(valBox, rightBox);
      article.appendChild(vcGrid);
      return article;
    }

    function populateStructuredRoadmapBody(card, proj) {
      const rm = normalizeProjectRoadmapView(proj);
      const outcomes = rm.outcomes;
      const steps = rm.steps;
      const sum = rm.summary;
      const artByKey = rm.artByKey;
      const pid = proj.project_id;
      const activeStepsTotal = Math.max(0, sum.steps_total - sum.steps_deferred);
      const waitingTotal = sum.steps_blocked + sum.steps_sketch;

      const outcomeByKey = new Map();
      outcomes.forEach((o) => outcomeByKey.set(o.key, o));
      const stepByKey = new Map();
      steps.forEach((s) => stepByKey.set(s.key, s));

      let curFilter = roadmapFilterByProject.get(pid) || "overview";
      if (curFilter.startsWith("outcome:")) {
        const wantOutKey = curFilter.slice("outcome:".length);
        if (!outcomeByKey.has(wantOutKey)) {
          curFilter = "overview";
          roadmapFilterByProject.set(pid, "overview");
        }
      } else if (curFilter === "deferred" && sum.steps_deferred === 0) {
        curFilter = "overview";
        roadmapFilterByProject.set(pid, "overview");
      }

      const head = document.createElement("div");
      head.className = "map-head";
      const h2 = document.createElement("h2");
      h2.className = "map-title";
      h2.textContent = "Карта проекта · Цели по результатам (" + outcomes.length + ") и шаги (" + steps.length + ")";

      const pillsRow = document.createElement("div");
      pillsRow.className = "rm-pills-row";
      pillsRow.appendChild(makeRmPill("✓ Вех закрыто: " + sum.outcomes_done + " / " + sum.outcomes_total, "is-done"));
      pillsRow.appendChild(makeRmPill("✓ Шагов готово: " + sum.steps_done + " / " + activeStepsTotal + " (" + sum.progress_pct + "%)", "is-done"));
      pillsRow.appendChild(makeRmPill("▶ В работе: " + sum.steps_in_progress, "is-focus"));
      pillsRow.appendChild(makeRmPill("⇉ Можно параллельно: " + sum.steps_ready, "is-parallel"));
      if (waitingTotal > 0) {
        pillsRow.appendChild(makeRmPill("⏳ Ждут условий: " + waitingTotal, "is-blocked"));
      }
      if (sum.steps_deferred > 0) {
        pillsRow.appendChild(makeRmPill("Отложено: " + sum.steps_deferred, "is-deferred"));
      }
      pillsRow.appendChild(makeRmPill("версия v" + (proj.state_version || 1), ""));
      head.append(h2, pillsRow);
      card.appendChild(head);

      const barTrack = document.createElement("div");
      barTrack.className = "map-progress-track";
      const barFill = document.createElement("div");
      barFill.className = "map-progress-fill";
      barFill.style.width = sum.progress_pct + "%";
      barTrack.appendChild(barFill);
      card.appendChild(barTrack);

      // 1. Outcome milestones ribbon
      const outGrid = document.createElement("div");
      outGrid.id = "projectOutcomesGrid";
      outGrid.className = "outcomes-grid";
      outcomes.forEach((o) => {
        const isSelected = curFilter === ("outcome:" + o.key);
        const oCard = document.createElement("div");
        oCard.id = "outcomeCard_" + pid + "_" + o.key;
        let oCls = "outcome-card";
        let badgePill = null;
        let fillCls = "outcome-mini-fill";
        let rightStatNode = document.createElement("span");

        if (o.status === "done") {
          oCls += " is-done";
          badgePill = makeRmPill("✓ Достигнута", "is-done");
          fillCls += " is-done";
          rightStatNode.textContent = o.artifact_keys.length > 0 ? "Артефакты ✓" : "Веха закрыта ✓";
        } else if (o.status === "awaiting_artifact") {
          badgePill = makeRmPill("⏳ Ждёт артефакта", "is-blocked");
          rightStatNode.className = "outcome-stat-warn";
          rightStatNode.textContent = "Ждёт 📄 " + o.unready_artifact_keys.join(", ");
        } else if (o.status === "in_progress") {
          oCls += " is-in-progress";
          badgePill = makeRmPill("▶ В работе", "is-focus");
          if (o.ready_steps > 0) {
            rightStatNode.className = "outcome-stat-parallel";
            rightStatNode.textContent = "⇉ +" + o.ready_steps + " параллельно";
          } else {
            rightStatNode.textContent = o.in_progress_steps + " в работе";
          }
        } else if (o.status === "ready") {
          oCls += " is-ready";
          badgePill = makeRmPill("⇉ Параллельно", "is-parallel");
          fillCls += " is-ready";
          rightStatNode.className = "outcome-stat-parallel";
          rightStatNode.textContent = "⇉ " + o.ready_steps + " доступны сейчас";
        } else if (o.status === "sketch") {
          oCls += " is-sketch";
          badgePill = makeRmPill("✎ Набросок (" + o.sketch_total_steps + ")", "is-sketch");
          rightStatNode.className = "outcome-stat-sketch";
          rightStatNode.textContent = "Уточнить перед стартом";
        } else if (o.status === "deferred") {
          oCls += " is-deferred";
          badgePill = makeRmPill("Отложена", "is-deferred");
          rightStatNode.textContent = "отложено шагов: " + o.deferred_steps;
        } else {
          badgePill = makeRmPill("⏳ Ждёт условий", "is-blocked");
          if (o.sketch_total_steps > 0) {
            rightStatNode.className = "outcome-stat-sketch";
            rightStatNode.textContent = "набросков: " + o.sketch_total_steps;
          } else {
            rightStatNode.textContent = "ожидает предшественников";
          }
        }
        if (isSelected) {
          oCls += " is-selected-outcome";
        }
        oCard.className = oCls;
        oCard.addEventListener("click", () => {
          const targetFilter = "outcome:" + o.key;
          roadmapFilterByProject.set(pid, curFilter === targetFilter ? "overview" : targetFilter);
          render();
        });

        const topWrap = document.createElement("div");
        const oTop = document.createElement("div");
        oTop.className = "outcome-top";
        const oNum = document.createElement("span");
        oNum.className = "outcome-num";
        oNum.textContent = "Цель " + o.index + (isSelected ? " · выбран фильтр" : "");
        oTop.append(oNum, badgePill);

        const oTitle = document.createElement("div");
        oTitle.className = "outcome-title";
        oTitle.textContent = o.title;

        const oRes = document.createElement("div");
        oRes.className = "outcome-result";
        oRes.textContent = o.result;
        topWrap.append(oTop, oTitle, oRes);

        const footWrap = document.createElement("div");
        footWrap.className = "outcome-foot";

        const chkBox = document.createElement("div");
        chkBox.className = "outcome-check";
        const chkLbl = document.createElement("span");
        chkLbl.className = "outcome-check-label";
        chkLbl.textContent = "Приёмка вехи: ";
        const chkTxt = document.createElement("span");
        let artSuffix = "";
        if (o.artifact_keys.length > 0) {
          const artLabels = o.artifact_keys.map((ak) => {
            const art = artByKey.get(ak);
            const okMark = art && (art.status === "verified" || art.status === "ready") ? " ✓" : "";
            return "📄 " + ak + okMark;
          });
          artSuffix = " · " + artLabels.join(", ");
        }
        chkTxt.textContent = o.check + artSuffix;
        chkBox.append(chkLbl, chkTxt);

        const miniBar = document.createElement("div");
        miniBar.className = "outcome-mini-bar";
        const miniFill = document.createElement("div");
        miniFill.className = fillCls;
        miniFill.style.width = o.progress_pct + "%";
        miniBar.appendChild(miniFill);

        const statsRow = document.createElement("div");
        statsRow.className = "outcome-stats";
        const leftStat = document.createElement("span");
        leftStat.textContent = o.active_steps > 0
          ? (o.done_steps + " / " + o.active_steps + " готово (" + o.progress_pct + "%)"
            + (o.deferred_steps > 0 ? (" · отл.: " + o.deferred_steps) : ""))
          : "0 активных (все отложены)";
        statsRow.append(leftStat, rightStatNode);

        footWrap.append(chkBox, miniBar, statsRow);
        oCard.append(topWrap, footWrap);
        outGrid.appendChild(oCard);
      });
      card.appendChild(outGrid);

      // 2. Parallel workstreams & dependency lanes
      const lanesOrder = [];
      const stepsByLane = new Map();
      steps.forEach((s) => {
        const outObj = outcomeByKey.get(s.outcome_key);
        const laneKey = s.track || (outObj ? ("Цель " + outObj.index + ": " + outObj.title) : "Основной поток");
        if (!stepsByLane.has(laneKey)) {
          stepsByLane.set(laneKey, []);
          lanesOrder.push(laneKey);
        }
        stepsByLane.get(laneKey).push(s);
      });

      const streamsBox = document.createElement("div");
      streamsBox.id = "projectStreamsBox";
      streamsBox.className = "streams-box";

      const streamsHead = document.createElement("div");
      streamsHead.className = "streams-head";
      const streamsTitle = document.createElement("div");
      streamsTitle.className = "streams-title";
      streamsTitle.textContent = "Потоки работ и зависимости (параллельность вычисляется по готовым шагам и артефактам)";
      const legend = document.createElement("div");
      legend.className = "legend-row";
      [
        ["#3fb950", "Выполнено (" + sum.steps_done + ")"],
        ["#58a6ff", "В работе (" + sum.steps_in_progress + ")"],
        ["#2dd4bf", "Доступно параллельно (" + sum.steps_ready + ")"],
        ["#d29922", "Ждёт условий / набросок (" + waitingTotal + ")"]
      ].forEach((pair) => {
        const item = document.createElement("span");
        item.className = "legend-item";
        const dot = document.createElement("span");
        dot.className = "lg-dot";
        dot.style.background = pair[0];
        const lbl = document.createElement("span");
        lbl.textContent = pair[1];
        item.append(dot, lbl);
        legend.appendChild(item);
      });
      streamsHead.append(streamsTitle, legend);
      streamsBox.appendChild(streamsHead);

      lanesOrder.forEach((laneKey) => {
        const laneSteps = stepsByLane.get(laneKey) || [];
        const laneRow = document.createElement("div");
        laneRow.className = "lane-row";

        const laneLabel = document.createElement("div");
        laneLabel.className = "lane-label";
        const laneName = document.createElement("span");
        laneName.className = "lane-name";
        laneName.textContent = "Поток · " + laneKey;

        const laneSub = document.createElement("span");
        const laneInProg = laneSteps.filter((s) => s.effective_status === "in_progress").length;
        const laneReady = laneSteps.filter((s) => s.effective_status === "ready").length;
        const laneDone = laneSteps.filter((s) => s.effective_status === "done").length;
        const laneExtUnmet = [];
        laneSteps.forEach((s) => {
          const extSet = new Set(s.external_artifact_keys);
          s.unmet_artifact_keys.forEach((ak) => {
            if (extSet.has(ak) && !laneExtUnmet.includes(ak)) laneExtUnmet.push(ak);
          });
        });

        if (laneExtUnmet.length > 0 && laneInProg === 0 && laneReady === 0) {
          laneSub.className = "lane-sub is-amber";
          laneSub.textContent = "Внешний вход: 📄 " + laneExtUnmet.join(", ");
        } else if (laneInProg > 0 && laneReady > 0) {
          laneSub.className = "lane-sub is-teal";
          laneSub.textContent = "▶ " + laneInProg + " в работе · ⇉ " + laneReady + " параллельно";
        } else if (laneInProg > 0) {
          laneSub.className = "lane-sub is-focus";
          laneSub.textContent = "▶ " + laneInProg + " в работе";
        } else if (laneReady > 0) {
          laneSub.className = "lane-sub is-teal";
          laneSub.textContent = "⇉ " + laneReady + " доступно параллельно";
        } else if (laneDone === laneSteps.length && laneDone > 0) {
          laneSub.className = "lane-sub is-done";
          laneSub.textContent = "✓ Все шаги потока выполнены";
        } else {
          laneSub.className = "lane-sub";
          laneSub.textContent = "Готово: " + laneDone + " из " + laneSteps.length;
        }
        laneLabel.append(laneName, laneSub);

        const laneFlow = document.createElement("div");
        laneFlow.className = "lane-flow";

        let idxCursor = 0;
        const leadingDone = [];
        while (idxCursor < laneSteps.length && laneSteps[idxCursor].effective_status === "done") {
          leadingDone.push(laneSteps[idxCursor]);
          idxCursor += 1;
        }
        const collapseLeadingDone = leadingDone.length >= 2
          && (idxCursor < laneSteps.length || leadingDone.length > 3);
        const renderedLaneSteps = collapseLeadingDone ? laneSteps.slice(idxCursor) : laneSteps;

        if (collapseLeadingDone) {
          const sumNode = document.createElement("div");
          sumNode.className = "flow-node is-done";
          sumNode.addEventListener("click", () => {
            roadmapFilterByProject.set(pid, "done");
            render();
          });
          const fnTop = document.createElement("div");
          fnTop.className = "fn-top";
          const fnId = document.createElement("span");
          fnId.className = "fn-id mono";
          fnId.textContent = formatStepIndexSpan(leadingDone);
          const fnSt = document.createElement("span");
          fnSt.className = "fn-state st-done";
          fnSt.textContent = "✓ Готово (" + leadingDone.length + ")";
          fnTop.append(fnId, fnSt);

          const fnTitle = document.createElement("div");
          fnTitle.className = "fn-title";
          fnTitle.textContent = leadingDone[leadingDone.length - 1].title
            + (leadingDone.length > 1 ? (" (и ещё " + (leadingDone.length - 1) + ")") : "");

          const prodInDone = [];
          leadingDone.forEach((ds) => {
            ds.produces_artifacts.forEach((ak) => {
              if (!prodInDone.includes(ak)) prodInDone.push(ak);
            });
          });
          sumNode.append(fnTop, fnTitle);
          if (prodInDone.length > 0) {
            const fnDep = document.createElement("div");
            fnDep.className = "fn-dep";
            fnDep.textContent = "Выпущено: ✓ 📄 " + prodInDone.join(", ");
            sumNode.appendChild(fnDep);
          }
          laneFlow.appendChild(sumNode);
        }

        renderedLaneSteps.forEach((s) => {
          const node = document.createElement("div");
          let nCls = "flow-node";
          let stCls = "fn-state";
          let stText = "";
          let depText = "";

          if (s.effective_status === "done") {
            nCls += " is-done";
            stCls += " st-done";
            stText = "✓ Готово";
            depText = s.produces_artifacts.length > 0
              ? ("Выпущено: ✓ 📄 " + s.produces_artifacts.join(", "))
              : "Проверено ✓";
          } else if (s.effective_status === "in_progress") {
            nCls += " is-in-progress";
            stCls += " st-work";
            stText = "▶ В работе";
            const metRefs = s.depends_on.map((dk) => {
              const t = stepByKey.get(dk);
              return t ? ("#" + padStepNum(t.index)) : dk;
            }).concat(s.requires_artifacts.map((ak) => "📄 " + ak));
            depText = metRefs.length > 0 ? ("Опора: ✓ " + metRefs.join(", ")) : "Активный шаг";
          } else if (s.effective_status === "ready") {
            nCls += " is-ready";
            stCls += " st-ready";
            stText = "⇉ Параллельно";
            const readyRefs = s.depends_on.map((dk) => {
              const t = stepByKey.get(dk);
              return t ? ("#" + padStepNum(t.index)) : dk;
            }).concat(s.requires_artifacts.map((ak) => "📄 " + ak));
            depText = readyRefs.length > 0
              ? ("Условия готовы: ✓ " + readyRefs.join(", "))
              : "Готов к параллельному старту";
          } else if (s.effective_status === "deferred") {
            nCls += " is-deferred";
            stCls += " st-deferred";
            stText = "Отложено";
            depText = s.defer_reason;
          } else {
            const isSk = s.detail === "sketch";
            nCls += isSk ? " is-sketch" : " is-blocked";
            stCls += isSk ? " st-sketch" : " st-wait";
            stText = s.effective_status === "sketch"
              ? "✎ Набросок"
              : (isSk ? "✎ Набросок · ждёт" : "⏳ Ждёт условий");
            const extSet = new Set(s.external_artifact_keys);
            const waitParts = s.unmet_step_keys.map((uk) => {
              const t = stepByKey.get(uk);
              return t ? ("#" + padStepNum(t.index)) : uk;
            }).concat(s.unmet_artifact_keys.map((ak) => {
              return "📄 " + ak + (extSet.has(ak) ? " (внешний)" : "");
            }));
            depText = waitParts.length > 0
              ? ("Ждёт: " + waitParts.join(", "))
              : "Уточнить детали шага до detailed";
          }

          node.className = nCls;
          node.addEventListener("click", () => {
            roadmapFilterByProject.set(pid, "outcome:" + s.outcome_key);
            render();
          });

          const fnTop = document.createElement("div");
          fnTop.className = "fn-top";
          const fnId = document.createElement("span");
          fnId.className = "fn-id mono";
          fnId.textContent = "#" + padStepNum(s.index) + " · " + s.key;
          const fnSt = document.createElement("span");
          fnSt.className = stCls;
          fnSt.textContent = stText;
          fnTop.append(fnId, fnSt);

          const fnTitle = document.createElement("div");
          fnTitle.className = "fn-title";
          fnTitle.textContent = s.title;
          node.append(fnTop, fnTitle);
          if (depText) {
            const fnDep = document.createElement("div");
            fnDep.className = "fn-dep";
            fnDep.textContent = depText;
            node.appendChild(fnDep);
          }
          laneFlow.appendChild(node);
        });

        laneRow.append(laneLabel, laneFlow);
        streamsBox.appendChild(laneRow);
      });
      card.appendChild(streamsBox);

      // 3. Step cards with interactive filter chips (`value`, `check`, `evidence`, `defer_reason`)
      const stepsBox = document.createElement("div");
      stepsBox.id = "projectStepsSection";
      stepsBox.className = "roadmap-steps-box";

      const doneOnly = steps.filter((s) => s.effective_status === "done");
      const focusAndReady = steps.filter((s) => s.effective_status === "in_progress" || s.effective_status === "ready");
      const readyOnly = steps.filter((s) => s.effective_status === "ready");
      const waitingOnly = steps.filter((s) => s.effective_status === "blocked" || s.effective_status === "sketch");
      const deferredOnly = steps.filter((s) => s.effective_status === "deferred");

      const filterBar = document.createElement("div");
      filterBar.id = "roadmapFilterBar";
      filterBar.className = "roadmap-filter-bar";

      const stepsHeading = document.createElement("h3");
      stepsHeading.className = "roadmap-steps-title";
      stepsHeading.textContent = "Шаги проекта (" + steps.length + "): ценность для проекта, проверка и результат";

      const chipsWrap = document.createElement("div");
      chipsWrap.className = "roadmap-filter-chips";
      const chipDefs = [
        { id: "overview", label: "Обзор по ходу пьесы" },
        { id: "focus", label: "Фокус и параллельные (" + focusAndReady.length + ")" },
        { id: "ready", label: "⇉ Можно параллельно (" + readyOnly.length + ")" },
        { id: "waiting", label: "⏳ Ждут условий (" + waitingOnly.length + ")" },
        { id: "done", label: "✓ Выполнено (" + doneOnly.length + ")" }
      ];
      if (deferredOnly.length > 0) {
        chipDefs.push({ id: "deferred", label: "Отложено (" + deferredOnly.length + ")" });
      }
      chipDefs.push({ id: "all", label: "Все шаги (" + steps.length + ")" });

      chipDefs.forEach((c) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.id = "roadmapFilterBtn_" + c.id;
        btn.className = "f-chip" + (curFilter === c.id ? " is-active" : "");
        btn.textContent = c.label;
        btn.addEventListener("click", () => {
          roadmapFilterByProject.set(pid, c.id);
          render();
        });
        chipsWrap.appendChild(btn);
      });

      if (curFilter.startsWith("outcome:")) {
        const selOut = outcomeByKey.get(curFilter.slice("outcome:".length));
        const clearBtn = document.createElement("button");
        clearBtn.type = "button";
        clearBtn.id = "roadmapFilterBtn_clearOutcome";
        clearBtn.className = "f-chip is-active is-outcome-chip";
        clearBtn.textContent = "Веха " + (selOut ? (selOut.index + ": " + selOut.title) : "") + " ×";
        clearBtn.addEventListener("click", () => {
          roadmapFilterByProject.set(pid, "overview");
          render();
        });
        chipsWrap.appendChild(clearBtn);
      }

      filterBar.append(stepsHeading, chipsWrap);
      stepsBox.appendChild(filterBar);

      function buildStepListNode(items) {
        const listNode = document.createElement("div");
        listNode.className = "step-list";
        items.forEach((item) => {
          listNode.appendChild(makeRoadmapStepCard(proj, item, stepByKey, outcomeByKey));
        });
        return listNode;
      }

      if (curFilter === "overview") {
        const expandDone = Boolean(roadmapExpandDoneByProject.get(pid));
        if (doneOnly.length > 1) {
          const shownDone = expandDone ? doneOnly : doneOnly.slice(-1);
          const collapsedCount = doneOnly.length - shownDone.length;
          const toggleDoneBtn = document.createElement("button");
          toggleDoneBtn.type = "button";
          toggleDoneBtn.id = "toggleDoneStepsBtn_" + pid;
          toggleDoneBtn.className = "collapsed-done-bar";

          const leftWrap = document.createElement("span");
          const stSpan = document.createElement("span");
          stSpan.className = "collapsed-done-strong";
          stSpan.textContent = "✓ Выполнено шагов: " + doneOnly.length + " из " + activeStepsTotal;
          const restSpan = document.createElement("span");
          const lastDone = doneOnly[doneOnly.length - 1];
          restSpan.textContent = collapsedCount > 0
            ? (" — свёрнуто ещё " + collapsedCount + ", ниже показан шаг #" + padStepNum(lastDone.index) + " с результатом проверки")
            : (" — показаны все " + doneOnly.length + " выполненных шагов");
          leftWrap.append(stSpan, restSpan);

          const togglePill = makeRmPill(
            collapsedCount > 0 ? "Показать все выполненные ▾" : "Свернуть список ▴",
            ""
          );
          toggleDoneBtn.append(leftWrap, togglePill);
          toggleDoneBtn.addEventListener("click", () => {
            roadmapExpandDoneByProject.set(pid, !expandDone);
            render();
          });
          stepsBox.appendChild(toggleDoneBtn);
          stepsBox.appendChild(buildStepListNode(shownDone));
        } else if (doneOnly.length === 1) {
          const capD = document.createElement("div");
          capD.className = "roadmap-group-caption";
          capD.textContent = "Выполнено (1)";
          stepsBox.append(capD, buildStepListNode(doneOnly));
        }

        if (focusAndReady.length > 0) {
          const capF = document.createElement("div");
          capF.className = "roadmap-group-caption";
          capF.textContent = "Сейчас в работе и доступны параллельно (" + focusAndReady.length + ")";
          stepsBox.append(capF, buildStepListNode(focusAndReady));
        }

        if (waitingOnly.length > 0) {
          const expandWait = Boolean(roadmapExpandWaitingByProject.get(pid));
          const shownWait = (expandWait || waitingOnly.length <= 4) ? waitingOnly : waitingOnly.slice(0, 4);
          const hiddenWait = waitingOnly.length - shownWait.length;
          const capW = document.createElement("div");
          capW.className = "roadmap-group-caption";
          capW.textContent = "Ожидают условий и черновые наброски (" + waitingOnly.length + ")";
          stepsBox.append(capW, buildStepListNode(shownWait));
          if (waitingOnly.length > 4) {
            const toggleWaitBtn = document.createElement("button");
            toggleWaitBtn.type = "button";
            toggleWaitBtn.id = "toggleWaitingStepsBtn_" + pid;
            toggleWaitBtn.className = "collapsed-done-bar is-waiting-bar";
            const wLeft = document.createElement("span");
            const wStrong = document.createElement("span");
            wStrong.className = "collapsed-wait-strong";
            wStrong.textContent = hiddenWait > 0
              ? ("Свёрнуто ещё " + hiddenWait + " ожидающих шагов")
              : ("Показаны все " + waitingOnly.length + " ожидающих шагов");
            wLeft.appendChild(wStrong);
            const wPill = makeRmPill(
              hiddenWait > 0 ? ("Показать все ожидающие (" + waitingOnly.length + ") ▾") : "Свернуть дальние шаги ▴",
              ""
            );
            toggleWaitBtn.append(wLeft, wPill);
            toggleWaitBtn.addEventListener("click", () => {
              roadmapExpandWaitingByProject.set(pid, !expandWait);
              render();
            });
            stepsBox.appendChild(toggleWaitBtn);
          }
        }

        if (deferredOnly.length > 0) {
          const capDef = document.createElement("div");
          capDef.className = "roadmap-group-caption";
          capDef.textContent = "Отложено с причиной (" + deferredOnly.length + ")";
          stepsBox.append(capDef, buildStepListNode(deferredOnly));
        }
      } else {
        let filteredSteps = steps;
        if (curFilter === "focus") filteredSteps = focusAndReady;
        else if (curFilter === "ready") filteredSteps = readyOnly;
        else if (curFilter === "waiting") filteredSteps = waitingOnly;
        else if (curFilter === "done") filteredSteps = doneOnly;
        else if (curFilter === "deferred") filteredSteps = deferredOnly;
        else if (curFilter.startsWith("outcome:")) {
          const targetOutKey = curFilter.slice("outcome:".length);
          filteredSteps = steps.filter((s) => s.outcome_key === targetOutKey);
        }

        if (filteredSteps.length === 0) {
          const emptyMsg = document.createElement("div");
          emptyMsg.className = "section-sub";
          emptyMsg.textContent = "В выбранном фильтре шагов сейчас нет.";
          stepsBox.appendChild(emptyMsg);
        } else {
          stepsBox.appendChild(buildStepListNode(filteredSteps));
        }
      }

      card.appendChild(stepsBox);
    }

    function makeProjectMapCard(proj) {
      const doneItems = proj.done_items || [];
      const remItems = proj.remaining_items || [];
      const defItems = proj.deferred_items || [];
      const isCompleted = proj.status === "completed" || proj.phase === "completed";
      const total = doneItems.length + remItems.length;
      const pct = total > 0 ? Math.round((doneItems.length / total) * 100) : (doneItems.length > 0 ? 100 : 0);

      const card = document.createElement("div");
      card.className = "project-map-card";

      const goalText = String(proj.goal || "").trim();
      const goalSpecText = String(proj.goal_spec || "").trim();
      if (goalText || goalSpecText) {
        const goalBox = document.createElement("div");
        goalBox.id = "projectGoalBox";
        goalBox.className = "project-goal-box";

        const goalHead = document.createElement("div");
        goalHead.className = "project-goal-head";
        goalHead.textContent = "Цель проекта и ожидаемый результат";
        goalBox.appendChild(goalHead);

        if (goalText) {
          const goalP = document.createElement("div");
          goalP.id = "projectGoalHeadline";
          goalP.className = "project-goal-line";
          goalP.textContent = goalText;
          goalBox.appendChild(goalP);
        }

        if (goalSpecText) {
          const specDet = document.createElement("details");
          specDet.id = "projectGoalSpecDetails";
          specDet.className = "goal-spec-details";
          let wasSpecOpen = !closedGoalSpecProjects.has(proj.project_id);
          if (wasSpecOpen) {
            specDet.open = true;
          }
          specDet.addEventListener("toggle", () => {
            const nowOpen = Boolean(specDet.open);
            if (nowOpen === wasSpecOpen) return;
            wasSpecOpen = nowOpen;
            if (nowOpen) closedGoalSpecProjects.delete(proj.project_id);
            else closedGoalSpecProjects.add(proj.project_id);
          });
          const specSum = document.createElement("summary");
          specSum.textContent = "Формальное описание цели и критерии завершения";
          const specBody = document.createElement("div");
          specBody.id = "projectGoalSpecBody";
          specBody.className = "raw-body";
          renderStructuredDetails(specBody, goalSpecText);
          specDet.append(specSum, specBody);
          goalBox.appendChild(specDet);
        }
        card.appendChild(goalBox);
      }

      if (hasStructuredRoadmap(proj)) {
        populateStructuredRoadmapBody(card, proj);
        return card;
      }

      const head = document.createElement("div");
      head.className = "map-head";
      const h2 = document.createElement("h2");
      h2.className = "map-title";
      h2.textContent = "Карта проекта · Сделано и осталось";
      const progTag = document.createElement("span");
      progTag.className = "stat-pill";
      const defSuffix = defItems.length > 0 ? (" · отложено: " + defItems.length) : "";
      progTag.textContent = total > 0
        ? ("Выполнено " + doneItems.length + " из " + total + " (" + pct + "%)" + defSuffix + " · версия v" + (proj.state_version || 1))
        : ("Выполнено 0" + defSuffix + " · версия v" + (proj.state_version || 1));
      head.append(h2, progTag);
      card.appendChild(head);

      const track = document.createElement("div");
      track.className = "map-progress-track";
      const fill = document.createElement("div");
      fill.className = "map-progress-fill";
      fill.style.width = pct + "%";
      track.appendChild(fill);
      card.appendChild(track);

      const grid = document.createElement("div");
      grid.className = "summary-grid";

      const doneCol = document.createElement("div");
      doneCol.className = "summary-col";
      const doneLab = document.createElement("div");
      doneLab.className = "sum-item-label";
      doneLab.textContent = "Сделано по проекту (" + doneItems.length + ")";
      doneCol.appendChild(doneLab);
      const doneList = document.createElement("div");
      doneList.className = "map-checklist";
      const hasEmptyPlan = doneItems.length === 0 && remItems.length === 0 && defItems.length === 0;
      if (doneItems.length === 0) {
        const emptyD = document.createElement("div");
        emptyD.className = "section-sub";
        if (isCompleted) {
          emptyD.textContent = defItems.length > 0
            ? "Выполненных пунктов нет — задачи перенесены в отложенные."
            : "Выполненных пунктов нет.";
        } else if (!proj.developer_client) {
          emptyD.textContent = "Автор ещё не подключился к проекту.";
        } else if (hasEmptyPlan || Number(proj.review_count || 0) === 0) {
          emptyD.textContent = "Завершённых этапов пока нет — проект ждёт открытия и согласования Сессии № 1.";
        } else {
          emptyD.textContent = "Пока нет завершённых этапов — автор ведёт разработку первого согласованного этапа.";
        }
        doneList.appendChild(emptyD);
      } else {
        doneItems.forEach((itemTxt) => {
          const row = document.createElement("div");
          row.className = "map-check-row is-done-item";
          const ic = document.createElement("span");
          ic.className = "map-check-icon";
          ic.textContent = "✓";
          const tx = document.createElement("span");
          tx.textContent = itemTxt;
          row.append(ic, tx);
          doneList.appendChild(row);
        });
      }
      doneCol.appendChild(doneList);

      const remCol = document.createElement("div");
      remCol.className = "summary-col";
      const remLab = document.createElement("div");
      remLab.className = "sum-item-label";
      remLab.textContent = "Осталось сделать (" + remItems.length + ")";
      remCol.appendChild(remLab);
      const remList = document.createElement("div");
      remList.className = "map-checklist";
      if (remItems.length === 0) {
        const emptyR = document.createElement("div");
        emptyR.className = "section-sub";
        if (!isCompleted && hasEmptyPlan) {
          emptyR.textContent = "План этапов ещё не составлен — автор заполнит карту при старте работы.";
        } else if (doneItems.length > 0 && defItems.length === 0) {
          emptyR.textContent = "Все запланированные пункты выполнены ✓";
        } else if (doneItems.length > 0 && defItems.length > 0) {
          emptyR.textContent = "Оставшихся задач нет (часть перенесена в отложенные)";
        } else if (defItems.length > 0) {
          emptyR.textContent = "Оставшихся задач нет — пункты перенесены в отложенные с причиной";
        } else {
          emptyR.textContent = "Оставшихся задач нет";
        }
        remList.appendChild(emptyR);
      } else {
        const curStage = String(proj.current_stage || "").trim();
        remItems.forEach((itemTxt) => {
          const isCurrent = Boolean(curStage && itemTxt.trim() === curStage);
          const row = document.createElement("div");
          row.className = "map-check-row is-rem-item" + (isCurrent ? " is-current-stage" : "");
          const ic = document.createElement("span");
          ic.className = "map-check-icon";
          ic.textContent = isCurrent ? "▶" : "○";
          const tx = document.createElement("span");
          tx.textContent = itemTxt;
          row.append(ic, tx);
          remList.appendChild(row);
        });
      }
      remCol.appendChild(remList);

      grid.append(doneCol, remCol);
      card.appendChild(grid);

      if (defItems.length > 0) {
        const defBox = document.createElement("div");
        defBox.className = "map-deferred-box";
        const defLab = document.createElement("div");
        defLab.className = "sum-item-label";
        defLab.textContent = "Отложено с причиной (" + defItems.length + ")";
        defBox.appendChild(defLab);
        defItems.forEach((d) => {
          const dRow = document.createElement("div");
          dRow.className = "map-deferred-row";
          dRow.textContent = "— " + (d.item || "") + " · Причина: " + (d.reason || "");
          defBox.appendChild(dRow);
        });
        card.appendChild(defBox);
      }

      return card;
    }

    function shortCommitRef(ref) {
      const s = String(ref || "").trim();
      if (!s) return "";
      if (/^[0-9a-f]{13,64}$/i.test(s)) return s.slice(0, 12);
      return s.length > 28 ? (s.slice(0, 25) + "…") : s;
    }

    function commitsMatch(a, b) {
      const sa = String(a || "").trim().toLowerCase();
      const sb = String(b || "").trim().toLowerCase();
      if (!sa || !sb) return false;
      if (sa === sb) return true;
      if (!/^[0-9a-f]{7,64}$/.test(sa) || !/^[0-9a-f]{7,64}$/.test(sb)) return false;
      if (sa.length === sb.length) return false;
      return sa.length < sb.length ? sb.startsWith(sa) : sa.startsWith(sb);
    }

    function formatFindingsChipSuffix(fs) {
      if (!fs || !Number(fs.total)) return "";
      const openB = Number(fs.open_blocking || 0);
      const addrB = Number(fs.addressed_blocking || 0);
      const verB = Number(fs.verified_blocking || 0);
      const disB = Number(fs.dismissed_blocking || 0);
      const blkTot = Number(fs.blocking_total || 0);
      if (openB > 0 && addrB > 0) {
        return " · блокеры: " + openB + " откр., " + addrB + " испр. автором";
      }
      if (openB > 0) {
        return " · блокеры: " + openB + " откр.";
      }
      if (addrB > 0) {
        return " · блокеры: " + addrB + " испр. автором (ждут ревьюера)";
      }
      if (blkTot > 0) {
        if (verB > 0 && disB > 0) {
          return " · блокеры закрыты: " + (verB + disB) + "/" + blkTot + " (пров.: " + verB + ", снято: " + disB + ") ✓";
        }
        if (disB > 0) {
          return " · блокеры сняты: " + disB + "/" + blkTot + " ✓";
        }
        return " · блокеры проверены: " + verB + "/" + blkTot + " ✓";
      }
      return " · замечания: " + Number(fs.total);
    }

    function makeTurnVersionMetaNode(t) {
      if (!t) return null;
      const baseC = String(t.base_commit || "").trim();
      const headC = String(t.head_commit || "").trim();
      const revC = String(t.reviewed_commit || "").trim();
      const verif = String(t.verification || "").trim();
      if (!baseC && !headC && !revC && !verif) return null;

      const bar = document.createElement("div");
      bar.className = "turn-version-bar";
      if (baseC && headC) {
        const chip = document.createElement("span");
        chip.className = "version-chip is-head mono";
        chip.title = baseC + ".." + headC;
        chip.textContent = "Код: " + shortCommitRef(baseC) + " → " + shortCommitRef(headC);
        bar.appendChild(chip);
      } else if (headC) {
        const chip = document.createElement("span");
        chip.className = "version-chip is-head mono";
        chip.title = headC;
        chip.textContent = "Коммит автора: " + shortCommitRef(headC);
        bar.appendChild(chip);
      } else if (baseC) {
        const chip = document.createElement("span");
        chip.className = "version-chip mono";
        chip.title = baseC;
        chip.textContent = "База: " + shortCommitRef(baseC);
        bar.appendChild(chip);
      }
      if (revC) {
        const chip = document.createElement("span");
        chip.className = "version-chip is-reviewed mono";
        chip.title = revC;
        chip.textContent = "Проверен коммит: " + shortCommitRef(revC);
        bar.appendChild(chip);
      }
      if (verif) {
        const chip = document.createElement("span");
        chip.className = "version-chip is-verif";
        chip.textContent = "Проверки: " + verif;
        bar.appendChild(chip);
      }
      return bar;
    }

    function makeTurnQuestionMetaNode(t) {
      if (!t || t.action !== "ask_operator") return null;
      const opts = Array.isArray(t.options) ? t.options.map((x) => String(x || "").trim()).filter(Boolean) : [];
      const rec = String(t.recommendation || "").trim();
      if (opts.length === 0 && !rec) return null;

      const box = document.createElement("div");
      box.className = "turn-question-box";
      if (rec) {
        const recEl = document.createElement("div");
        recEl.className = "turn-question-rec";
        recEl.textContent = "★ Рекомендация: " + rec;
        box.appendChild(recEl);
      }
      if (opts.length > 0) {
        const ol = document.createElement("ol");
        ol.className = "turn-question-opts";
        opts.forEach((optText) => {
          const li = document.createElement("li");
          li.textContent = optText;
          ol.appendChild(li);
        });
        box.appendChild(ol);
      }
      return box;
    }

    function makeRoomVersionStrip(room) {
      const vb = room && room.version_binding;
      if (!vb || !vb.has_version_info) return null;

      const baseC = String(vb.base_commit || "").trim();
      const headC = String(vb.head_commit || "").trim();
      const revC = String(vb.reviewed_commit || "").trim();
      const authVer = String(vb.author_verification || "").trim();
      const revVer = String(vb.reviewer_verification || "").trim();

      const strip = document.createElement("div");
      strip.id = "roomVersionStrip_" + room.room_id;
      strip.className = "room-version-strip";

      const leftGroup = document.createElement("div");
      leftGroup.className = "version-chips-group";

      if (headC) {
        const hChip = document.createElement("span");
        hChip.className = "version-chip is-head mono";
        hChip.title = baseC ? (baseC + ".." + headC) : headC;
        hChip.textContent = baseC
          ? ("Версия автора: " + shortCommitRef(baseC) + " → " + shortCommitRef(headC))
          : ("Версия автора: " + shortCommitRef(headC));
        leftGroup.appendChild(hChip);
      } else if (baseC) {
        const bChip = document.createElement("span");
        bChip.className = "version-chip mono";
        bChip.title = baseC;
        bChip.textContent = "База: " + shortCommitRef(baseC);
        leftGroup.appendChild(bChip);
      }

      const isMatch = Boolean(vb.head_verified || (headC && revC && commitsMatch(headC, revC)));
      if (isMatch && revC) {
        const rChip = document.createElement("span");
        rChip.className = "version-chip is-verified mono";
        rChip.title = revC;
        rChip.textContent = "Проверено ревьюером: " + shortCommitRef(revC) + " ✓";
        leftGroup.appendChild(rChip);
      } else if (headC && revC && !isMatch) {
        const sChip = document.createElement("span");
        sChip.className = "version-chip is-stale mono";
        sChip.title = "автор=" + headC + ", проверено=" + revC;
        sChip.textContent = "Новая версия ждёт проверки (ревьюер проверял " + shortCommitRef(revC) + ")";
        leftGroup.appendChild(sChip);
      } else if (headC && !revC) {
        const pChip = document.createElement("span");
        pChip.className = "version-chip is-pending";
        pChip.textContent = "Ждёт подтверждения версии ревьюером";
        leftGroup.appendChild(pChip);
      } else if (revC) {
        const rOnly = document.createElement("span");
        rOnly.className = "version-chip is-verified mono";
        rOnly.title = revC;
        rOnly.textContent = "Проверено ревьюером: " + shortCommitRef(revC) + " ✓";
        leftGroup.appendChild(rOnly);
      }
      strip.appendChild(leftGroup);

      if (revVer || authVer) {
        const rightGroup = document.createElement("div");
        rightGroup.className = "version-chips-group";
        if (authVer && (!isMatch || !revVer)) {
          const avChip = document.createElement("span");
          avChip.className = "version-chip is-verif";
          avChip.textContent = "Проверки автора: " + authVer;
          rightGroup.appendChild(avChip);
        }
        if (revVer) {
          const rvChip = document.createElement("span");
          rvChip.className = "version-chip is-verif";
          rvChip.textContent = (isMatch || !headC || !revC)
            ? ("Проверки ревьюера: " + revVer)
            : ("Ревьюер @ " + shortCommitRef(revC) + ": " + revVer);
          rightGroup.appendChild(rvChip);
        }
        strip.appendChild(rightGroup);
      }
      return strip;
    }

    function describeFindingStatusMeta(finding) {
      const st = String((finding && finding.status) || "open");
      const sev = String((finding && finding.severity) || "blocking");
      if (st === "verified") {
        return {
          pillCls: "role-pill role-done",
          label: "Проверено ревьюером ✓",
          itemCls: "is-finding-verified",
          resPrefix: "Как исправлено: "
        };
      }
      if (st === "dismissed") {
        return {
          pillCls: "role-pill",
          label: "Снято ревьюером",
          itemCls: "is-finding-dismissed",
          resPrefix: "Причина снятия: "
        };
      }
      if (st === "addressed") {
        return {
          pillCls: "role-pill role-dev",
          label: "Исправлено автором · ждёт проверки",
          itemCls: "is-finding-addressed",
          resPrefix: "Исправление автора: "
        };
      }
      if (sev === "non_blocking") {
        return {
          pillCls: "role-pill role-user-msg",
          label: "Открыто · неблокер",
          itemCls: "is-finding-open-nonblocking",
          resPrefix: "Комментарий: "
        };
      }
      return {
        pillCls: "role-pill role-op",
        label: "Открыто · блокер",
        itemCls: "is-finding-open-blocking",
        resPrefix: "Комментарий: "
      };
    }

    function makeRoomFindingsBox(room) {
      const findings = Array.isArray(room && room.findings) ? room.findings : [];
      if (findings.length === 0) return null;

      const fs = room.findings_summary || {};
      const openBlocking = findings.filter((f) => f && f.severity !== "non_blocking" && f.status === "open").length;
      const addrBlocking = findings.filter((f) => f && f.severity !== "non_blocking" && f.status === "addressed").length;
      const verBlocking = findings.filter((f) => f && f.severity !== "non_blocking" && f.status === "verified").length;
      const disBlocking = findings.filter((f) => f && f.severity !== "non_blocking" && f.status === "dismissed").length;
      const blkTotal = Number(fs.blocking_total !== undefined ? fs.blocking_total : (openBlocking + addrBlocking + verBlocking + disBlocking));
      const nonBlkTotal = findings.length - blkTotal;

      const card = document.createElement("div");
      card.id = "roomFindingsCard_" + room.room_id;
      card.className = "room-findings-card";

      const head = document.createElement("div");
      head.className = "map-head";
      const h2 = document.createElement("h2");
      h2.className = "map-title";
      h2.textContent = "Реестр замечаний сессии (" + findings.length + ")";

      const headRight = document.createElement("div");
      headRight.className = "artifacts-head-right";

      if (openBlocking > 0) {
        const pOpen = document.createElement("span");
        pOpen.className = "stat-pill is-alert";
        pOpen.textContent = "Открыто блокеров: " + openBlocking;
        headRight.appendChild(pOpen);
      }
      if (addrBlocking > 0) {
        const pAddr = document.createElement("span");
        pAddr.className = "stat-pill is-addressed-pill";
        pAddr.textContent = "Исправлено автором (ждёт ревьюера): " + addrBlocking;
        headRight.appendChild(pAddr);
      }
      if (blkTotal > 0 && (verBlocking + disBlocking) > 0) {
        const allClosed = openBlocking === 0 && addrBlocking === 0;
        const pVer = document.createElement("span");
        pVer.className = allClosed ? "stat-pill is-ok-pill" : "stat-pill";
        if (verBlocking > 0 && disBlocking > 0) {
          pVer.textContent = "Закрыто блокеров: " + (verBlocking + disBlocking) + " из " + blkTotal
            + " (пров.: " + verBlocking + ", снято: " + disBlocking + ")"
            + (allClosed ? " ✓" : "");
        } else if (disBlocking > 0) {
          pVer.textContent = "Снято блокеров: " + disBlocking + " из " + blkTotal
            + (allClosed ? " ✓" : "");
        } else {
          pVer.textContent = "Проверено ревьюером: " + verBlocking + " из " + blkTotal
            + (allClosed ? " ✓" : "");
        }
        headRight.appendChild(pVer);
      }
      if (nonBlkTotal > 0) {
        const pNb = document.createElement("span");
        pNb.className = "stat-pill";
        pNb.textContent = "Неблокеры: " + nonBlkTotal;
        headRight.appendChild(pNb);
      }

      head.append(h2, headRight);
      card.appendChild(head);

      const list = document.createElement("div");
      list.className = "findings-list";

      findings.forEach((f) => {
        if (!f || !f.key) return;
        const stMeta = describeFindingStatusMeta(f);
        const isBlk = f.severity !== "non_blocking";

        const item = document.createElement("div");
        item.id = "roomFinding_" + room.room_id + "_" + f.key;
        item.className = "finding-item " + stMeta.itemCls;

        const itemHead = document.createElement("div");
        itemHead.className = "artifact-item-head";

        const titleRow = document.createElement("div");
        titleRow.className = "artifact-title-row";

        const sevPill = document.createElement("span");
        sevPill.className = "finding-sev-pill " + (isBlk ? "is-blocking" : "is-non-blocking");
        sevPill.textContent = isBlk ? "Блокер" : "Неблокер";

        const titleEl = document.createElement("span");
        titleEl.className = "artifact-title";
        titleEl.textContent = f.title || f.key;

        const keyEl = document.createElement("span");
        keyEl.className = "artifact-key-pill mono";
        keyEl.textContent = f.key;

        titleRow.append(sevPill, titleEl, keyEl);

        if (f.location) {
          const locEl = document.createElement("span");
          locEl.className = "artifact-loc-pill mono";
          locEl.textContent = f.location;
          titleRow.appendChild(locEl);
        }

        const metaRight = document.createElement("div");
        metaRight.className = "artifact-meta-right";

        if (f.status === "verified" && f.verified_commit) {
          const vcChip = document.createElement("span");
          vcChip.className = "version-chip is-verified mono";
          vcChip.title = f.verified_commit;
          vcChip.textContent = "@ " + shortCommitRef(f.verified_commit);
          metaRight.appendChild(vcChip);
        } else if (f.status === "addressed" && f.addressed_commit) {
          const acChip = document.createElement("span");
          acChip.className = "version-chip is-head mono";
          acChip.title = f.addressed_commit;
          acChip.textContent = "@ " + shortCommitRef(f.addressed_commit);
          metaRight.appendChild(acChip);
        }

        const stPill = document.createElement("span");
        stPill.className = stMeta.pillCls;
        stPill.textContent = stMeta.label;
        metaRight.appendChild(stPill);

        itemHead.append(titleRow, metaRight);
        item.appendChild(itemHead);

        if (f.resolution) {
          const resEl = document.createElement("div");
          resEl.className = "finding-resolution";
          resEl.textContent = stMeta.resPrefix + f.resolution;
          item.appendChild(resEl);
        }

        list.appendChild(item);
      });

      card.appendChild(list);
      return card;
    }

    function describeArtifactStatusMeta(status) {
      if (status === "verified") {
        return { pillCls: "role-pill role-done", label: "Проверено ревьюером ✓", itemCls: "is-art-verified" };
      }
      if (status === "ready") {
        return { pillCls: "role-pill role-user-msg", label: "Готово к проверке", itemCls: "is-art-ready" };
      }
      if (status === "in_progress") {
        return { pillCls: "role-pill role-dev", label: "В работе", itemCls: "is-art-in_progress" };
      }
      return { pillCls: "role-pill", label: "Запланировано", itemCls: "is-art-planned" };
    }

    function makeProjectArtifactsCard(proj) {
      const artifacts = Array.isArray(proj.artifacts) ? proj.artifacts : [];
      if (artifacts.length === 0) return null;

      const verifiedCount = artifacts.filter((a) => a && a.status === "verified").length;
      const readyCount = artifacts.filter((a) => a && a.status === "ready").length;
      const inProgCount = artifacts.filter((a) => a && a.status === "in_progress").length;
      const plannedCount = artifacts.filter((a) => a && a.status === "planned").length;
      const deliveredCount = verifiedCount + readyCount;
      const remainingArtCount = inProgCount + plannedCount;
      const expandableArts = artifacts.filter((a) => Boolean(a && a.key && a.has_content));

      const card = document.createElement("div");
      card.id = "projectArtifactsCard";
      card.className = "project-artifacts-card";

      const head = document.createElement("div");
      head.className = "map-head";
      const h2 = document.createElement("h2");
      h2.className = "map-title";
      h2.textContent = "Актуальные артефакты проекта (" + artifacts.length + ")";

      const headRight = document.createElement("div");
      headRight.className = "artifacts-head-right";

      const summaryPill = document.createElement("span");
      summaryPill.id = "projectArtifactsSummaryPill";
      summaryPill.className = "stat-pill";
      summaryPill.textContent = "Готово: " + deliveredCount + " из " + artifacts.length
        + (verifiedCount > 0 ? (" (проверено: " + verifiedCount + ")") : "")
        + (remainingArtCount > 0 ? (" · осталось: " + remainingArtCount) : " · все готовы ✓");
      headRight.appendChild(summaryPill);

      function areAllArtifactsOpen() {
        return expandableArts.length > 0 && expandableArts.every(
          (a) => openArtifactKeys.has(proj.project_id + ":" + a.key)
        );
      }

      let toggleAllArtsBtn = null;
      function syncToggleAllArtifactsLabel() {
        if (toggleAllArtsBtn) {
          toggleAllArtsBtn.textContent = areAllArtifactsOpen()
            ? "Свернуть все артефакты"
            : "Развернуть все артефакты";
        }
      }
      if (expandableArts.length > 0) {
        toggleAllArtsBtn = document.createElement("button");
        toggleAllArtsBtn.type = "button";
        toggleAllArtsBtn.id = "toggleAllArtifactsBtn";
        toggleAllArtsBtn.className = "copy-btn";
        syncToggleAllArtifactsLabel();
        toggleAllArtsBtn.addEventListener("click", () => {
          const collapseNow = areAllArtifactsOpen();
          let needsDetailFetch = false;
          expandableArts.forEach((a) => {
            const k = proj.project_id + ":" + a.key;
            if (collapseNow) {
              openArtifactKeys.delete(k);
            } else {
              openArtifactKeys.add(k);
              if (typeof a.content !== "string") needsDetailFetch = true;
            }
          });
          render();
          if (needsDetailFetch && !loadingProjectDetailIds.has(proj.project_id)) {
            catchUpRetrySeqByProject.delete(proj.project_id);
            loadProjectDetail(proj.project_id);
          }
        });
        headRight.appendChild(toggleAllArtsBtn);
      }

      head.append(h2, headRight);
      card.appendChild(head);

      const list = document.createElement("div");
      list.className = "artifact-list";

      artifacts.forEach((art) => {
        if (!art || !art.key) return;
        const stMeta = describeArtifactStatusMeta(art.status);
        const item = document.createElement("div");
        item.id = "projectArtifact_" + art.key;
        item.className = "artifact-item " + stMeta.itemCls;

        const itemHead = document.createElement("div");
        itemHead.className = "artifact-item-head";

        const titleRow = document.createElement("div");
        titleRow.className = "artifact-title-row";
        const titleEl = document.createElement("span");
        titleEl.className = "artifact-title";
        titleEl.textContent = art.title || art.key;
        const keyEl = document.createElement("span");
        keyEl.className = "artifact-key-pill mono";
        keyEl.textContent = art.key;
        titleRow.append(titleEl, keyEl);

        if (art.location) {
          const locEl = document.createElement("span");
          locEl.className = "artifact-loc-pill mono";
          locEl.textContent = art.location;
          titleRow.appendChild(locEl);
        }

        const metaRight = document.createElement("div");
        metaRight.className = "artifact-meta-right";
        const stPill = document.createElement("span");
        stPill.className = stMeta.pillCls;
        stPill.textContent = stMeta.label;
        metaRight.appendChild(stPill);
        if (art.updated_at) {
          const tEl = document.createElement("span");
          tEl.className = "turn-time mono";
          tEl.textContent = formatClock(art.updated_at);
          metaRight.appendChild(tEl);
        }
        itemHead.append(titleRow, metaRight);
        item.appendChild(itemHead);

        if (art.summary) {
          const sumEl = document.createElement("div");
          sumEl.className = "artifact-summary";
          sumEl.textContent = art.summary;
          item.appendChild(sumEl);
        }

        if (art.has_content) {
          const artDetKey = proj.project_id + ":" + art.key;
          const det = document.createElement("details");
          det.id = "artifactDetails_" + art.key;
          det.className = "raw-msg artifact-details";
          let wasArtOpen = openArtifactKeys.has(artDetKey);
          if (wasArtOpen) {
            det.open = true;
          }
          det.addEventListener("toggle", () => {
            const nowOpen = Boolean(det.open);
            if (nowOpen === wasArtOpen) return;
            wasArtOpen = nowOpen;
            if (nowOpen) {
              openArtifactKeys.add(artDetKey);
              if (typeof art.content !== "string" && !loadingProjectDetailIds.has(proj.project_id)) {
                catchUpRetrySeqByProject.delete(proj.project_id);
                loadProjectDetail(proj.project_id);
              }
            } else {
              openArtifactKeys.delete(artDetKey);
            }
            syncToggleAllArtifactsLabel();
          });

          const detSum = document.createElement("summary");
          detSum.textContent = "Читать актуальный артефакт";
          const detBody = document.createElement("div");
          detBody.id = "artifactContentBody_" + art.key;
          detBody.className = "raw-body";

          if (typeof art.content === "string" && art.content.length > 0) {
            const bar = document.createElement("div");
            bar.className = "artifact-details-bar";
            const copyArtBtn = document.createElement("button");
            copyArtBtn.type = "button";
            copyArtBtn.id = "copyArtifactBtn_" + art.key;
            copyArtBtn.className = "copy-btn";
            copyArtBtn.textContent = "Копировать артефакт";
            copyArtBtn.addEventListener("click", () => {
              copyTextToClipboard(
                art.content,
                () => {
                  copyArtBtn.textContent = "Скопировано ✓";
                  setTimeout(() => { copyArtBtn.textContent = "Копировать артефакт"; }, 1400);
                },
                () => {
                  copyArtBtn.textContent = "Не удалось скопировать";
                  setTimeout(() => { copyArtBtn.textContent = "Копировать артефакт"; }, 1400);
                }
              );
            });
            bar.appendChild(copyArtBtn);
            detBody.appendChild(bar);
            renderStructuredDetails(detBody, art.content);
          } else if (projectLoadError) {
            const errRow = document.createElement("div");
            errRow.className = "section-sub";
            errRow.textContent = "Не удалось догрузить актуальный текст артефакта (" + projectLoadError + "). ";
            const retryBtn = document.createElement("button");
            retryBtn.type = "button";
            retryBtn.id = "retryArtifactLoadBtn_" + art.key;
            retryBtn.className = "copy-btn";
            retryBtn.textContent = "Повторить загрузку";
            retryBtn.addEventListener("click", () => {
              catchUpRetrySeqByProject.delete(proj.project_id);
              loadProjectDetail(proj.project_id);
            });
            detBody.append(errRow, retryBtn);
          } else {
            const pendingRow = document.createElement("div");
            pendingRow.className = "section-sub";
            pendingRow.textContent = "Догрузка актуального содержимого артефакта...";
            detBody.appendChild(pendingRow);
          }

          det.append(detSum, detBody);
          item.appendChild(det);
        }

        list.appendChild(item);
      });

      card.appendChild(list);
      return card;
    }

    function renderProject(root, projectId) {
      activeMentionRefreshFn = null;
      const proj = mergeProjectForDetailView(projectId);
      const isDetailCaughtUp = isDetailCaughtUpToProject(activeProjectDetail, proj);
      const isHistoryComplete = Boolean(isDetailCaughtUp && !projectLoadError);
      const reviews = proj ? (proj.reviews || []) : [];
      const sortedAscReviews = reviews.slice().sort(
        (a, b) => (Number(a.review_number || 0) - Number(b.review_number || 0))
          || (Number(a.created_at || 0) - Number(b.created_at || 0))
          || String(a.room_id || "").localeCompare(String(b.room_id || ""))
      );
      const reviewsByRoomId = new Map();
      sortedAscReviews.forEach((r) => {
        if (r && r.room_id) reviewsByRoomId.set(r.room_id, r);
      });

      // Merge all operator messages across project and sessions by id once so header and feed share one source of truth.
      const allUnifiedOpsMap = new Map();
      function collectUnifiedOp(m) {
        if (!m || m.id === undefined || m.id === null) return;
        const id = Number(m.id);
        const prev = allUnifiedOpsMap.get(id);
        allUnifiedOpsMap.set(id, prev ? Object.assign({}, prev, m) : m);
      }
      if (proj) {
        (proj.operator_messages || []).forEach(collectUnifiedOp);
        collectUnifiedOp(proj.latest_operator_message);
        if (proj.active_room) {
          (proj.active_room.operator_messages || []).forEach(collectUnifiedOp);
          collectUnifiedOp(proj.active_room.latest_operator_message);
        }
        if (proj.latest_room) {
          (proj.latest_room.operator_messages || []).forEach(collectUnifiedOp);
          collectUnifiedOp(proj.latest_room.latest_operator_message);
        }
        sortedAscReviews.forEach((r) => {
          (r.operator_messages || []).forEach(collectUnifiedOp);
          collectUnifiedOp(r.latest_operator_message);
        });
      }
      const allUnifiedOps = Array.from(allUnifiedOpsMap.values());
      const humanOperatorMsgsCount = allUnifiedOps.filter((m) => m.kind !== "opponent_timeout").length;

      const backRow = document.createElement("div");
      backRow.className = "back-row";
      const backLeft = document.createElement("div");
      backLeft.className = "back-left";

      const backBtn = document.createElement("button");
      backBtn.type = "button";
      backBtn.className = "back-btn";
      backBtn.textContent = "← К проектам";
      backBtn.addEventListener("click", () => navigateToScreen("projects"));
      backLeft.appendChild(backBtn);

      if (proj) {
        const statsTag = document.createElement("span");
        statsTag.className = "stat-pill";
        if (isHistoryComplete) {
          statsTag.textContent = "Ревью: " + proj.review_count
            + (humanOperatorMsgsCount > 0 ? (" · сообщений оператора: " + humanOperatorMsgsCount) : "");
        } else {
          statsTag.textContent = "Ревью: " + proj.review_count
            + (humanOperatorMsgsCount > 0
              ? (" · сообщений оператора: ≥" + humanOperatorMsgsCount + " (неполная история)")
              : " · неполная история");
        }
        backLeft.appendChild(statsTag);
      }

      const fullUrl = window.location.origin + "/p/" + projectId;
      const linkBox = document.createElement("div");
      linkBox.className = "link-box";
      const urlSpan = document.createElement("span");
      urlSpan.className = "mono link-url";
      urlSpan.textContent = fullUrl;
      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.id = "copyProjectLinkBtn";
      copyBtn.className = "copy-btn";
      copyBtn.textContent = "Копировать ссылку проекта";
      copyBtn.addEventListener("click", () => {
        copyTextToClipboard(fullUrl, () => {
          copyBtn.textContent = "Скопировано ✓";
          setTimeout(() => { copyBtn.textContent = "Копировать ссылку проекта"; }, 1400);
        });
      });
      linkBox.append(urlSpan, copyBtn);
      backRow.append(backLeft, linkBox);
      root.appendChild(backRow);

      if (activeProjectMissing) {
        const missing = document.createElement("div");
        missing.className = "empty-card";
        missing.textContent = "Проект с кодом «" + projectId + "» не найден.";
        root.appendChild(missing);
        return;
      }

      if (!proj) {
        if (projectLoadError) {
          const errBox = document.createElement("div");
          errBox.className = "history-warn";
          errBox.textContent = "Не удалось загрузить проект «" + projectId + "» (" + projectLoadError + ").";
          root.appendChild(errBox);
          return;
        }
        const loading = document.createElement("div");
        loading.className = "empty-card";
        loading.textContent = "Загрузка проекта...";
        root.appendChild(loading);
        return;
      }

      const draftKey = "p:" + proj.project_id;
      const isCompleted = proj.status === "completed" || proj.phase === "completed";
      const curDraft = draftMessages.get(draftKey) || "";
      const isSending = sendingMessageRooms.has(draftKey);
      const curErr = messageErrorByRoom.get(draftKey) || "";
      const hasClosedUnsent = Boolean(isCompleted && (curDraft.trim() || isSending || curErr));
      const showSideCol = !isCompleted || hasClosedUnsent;

      const workspace = document.createElement("div");
      workspace.className = "room-workspace" + (!showSideCol ? " is-done" : "");
      const headerArea = document.createElement("div");
      headerArea.className = "room-header-area";
      const feedArea = document.createElement("div");
      feedArea.className = "room-feed-area";
      const sideCol = document.createElement("aside");
      sideCol.className = "room-side-col";

      const info = describeProjectStatus(proj);
      const headerCard = document.createElement("div");
      headerCard.className = "room-header-card";

      const h1 = document.createElement("h1");
      h1.className = "room-header-title";
      populateProjectHeadingNode(h1, proj, true);

      const banner = document.createElement("div");
      banner.className = "banner-now " + info.tone;
      const bLeft = document.createElement("div");
      bLeft.className = "banner-left";
      const bDot = document.createElement("span");
      bDot.className = "ball-chip-dot" + (info.hollowDot ? " is-hollow" : "");
      const bTexts = document.createElement("div");
      const bTitle = document.createElement("div");
      bTitle.className = "banner-title ball-chip-who";
      bTitle.textContent = info.bannerTitle || info.badge;
      bTexts.appendChild(bTitle);
      if (info.hint) {
        const bHint = document.createElement("div");
        bHint.className = "banner-hint ball-chip-who";
        bHint.textContent = info.hint;
        bTexts.appendChild(bHint);
      }
      bLeft.append(bDot, bTexts);

      const bRight = document.createElement("span");
      bRight.className = "mono ball-chip-who banner-timer";
      if (isCompleted) {
        bRight.textContent = "ревью: " + proj.review_count;
      } else {
        bRight.classList.add("js-elapsed");
        bRight.dataset.bare = "1";
        bRight.dataset.since = String(info.since || "");
        bRight.textContent = formatDuration(info.since);
      }
      banner.append(bLeft, bRight);
      headerCard.append(h1, banner);

      if (!isCompleted) {
        const actionsRow = document.createElement("div");
        actionsRow.id = "projectHeaderActions";
        actionsRow.className = "project-header-actions";

        const pauseControls = document.createElement("div");
        pauseControls.className = "project-pause-controls";
        const isPauseBusy = togglingPauseProjectIds.has(proj.project_id);

        if (!proj.operator_paused) {
          const reasonInput = document.createElement("input");
          reasonInput.type = "text";
          reasonInput.id = "projectPauseReasonInput";
          reasonInput.className = "pause-reason-input";
          reasonInput.placeholder = "Причина паузы (необязательно)";
          reasonInput.value = pauseReasonDraftByProject.get(proj.project_id) || "";
          reasonInput.disabled = isPauseBusy;
          reasonInput.addEventListener("input", () => {
            if (reasonInput.disabled) return;
            pauseReasonDraftByProject.set(proj.project_id, reasonInput.value);
          });
          reasonInput.addEventListener("keydown", (ev) => {
            if (ev.key === "Enter") {
              ev.preventDefault();
              toggleProjectPause(proj.project_id, true, { includeReasonDraft: true });
            }
          });
          pauseControls.appendChild(reasonInput);
        }

        const pauseBtn = document.createElement("button");
        pauseBtn.type = "button";
        pauseBtn.id = "projectPauseToggleBtn";
        pauseBtn.className = proj.operator_paused ? "create-btn-primary" : "create-btn-secondary";
        pauseBtn.disabled = isPauseBusy;
        pauseBtn.textContent = isPauseBusy
          ? "Обновление паузы..."
          : (proj.operator_paused ? "▶ Продолжить проект" : "⏸ Пауза у контрольной точки");
        pauseBtn.addEventListener("click", () => {
          toggleProjectPause(proj.project_id, !proj.operator_paused, { includeReasonDraft: true });
        });
        pauseControls.appendChild(pauseBtn);

        const pauseErrEl = document.createElement("span");
        pauseErrEl.id = "projectPauseError";
        pauseErrEl.className = "composer-err";
        pauseErrEl.textContent = pauseErrorByProject.get(proj.project_id) || "";

        actionsRow.append(pauseControls, pauseErrEl);
        headerCard.appendChild(actionsRow);
      }

      headerArea.appendChild(headerCard);
      if (!isCompleted && (!proj.developer_client || !proj.reviewer_client)) {
        const projHasOpenRev = Boolean(proj.active_room && proj.active_room.ball !== "done");
        headerArea.appendChild(makeOnboardingInvitesCard({
          isProject: true,
          fullUrl: fullUrl,
          developerClient: proj.developer_client,
          reviewerClient: proj.reviewer_client,
          projectPhase: proj.phase,
          reviewCount: Number(proj.review_count || 0),
          operatorPaused: Boolean(proj.operator_paused),
          hasOpenReview: projHasOpenRev
        }));
      }
      headerArea.appendChild(makeProjectMapCard(proj));
      const artifactsCard = makeProjectArtifactsCard(proj);
      if (artifactsCard) {
        headerArea.appendChild(artifactsCard);
      }

      if (projectLoadError) {
        const warn = document.createElement("div");
        warn.id = "projectHistoryWarn";
        warn.className = "history-warn";
        const warnTxt = document.createElement("span");
        warnTxt.textContent = "Не удалось догрузить полную историю проекта (" + projectLoadError + "). Показана актуальная сводка из потока событий. ";
        const retryProjBtn = document.createElement("button");
        retryProjBtn.type = "button";
        retryProjBtn.id = "retryProjectDetailLoadBtn";
        retryProjBtn.className = "copy-btn";
        retryProjBtn.textContent = "Повторить загрузку";
        retryProjBtn.addEventListener("click", () => {
          catchUpRetrySeqByProject.delete(proj.project_id);
          loadProjectDetail(proj.project_id);
        });
        warn.append(warnTxt, retryProjBtn);
        warn.style.marginTop = "14px";
        warn.style.marginBottom = "0";
        headerArea.appendChild(warn);
      }

      // Composer ALWAYS stays bound to the active project (`draftKey = "p:" + proj.project_id`), never to an archived review tab!
      if (!isCompleted) {
        if (expandedComposerRooms.has(draftKey) || Boolean(curDraft) || isSending || Boolean(curErr)) {
          sideCol.classList.add("is-composer-expanded");
        }

        const collapsedBar = document.createElement("div");
        collapsedBar.className = "composer-collapsed-bar";
        const openBtn = document.createElement("button");
        openBtn.type = "button";
        openBtn.id = "openComposerBtn";
        openBtn.className = "composer-open-btn";
        openBtn.textContent = "Написать в проект";
        const collapsedHint = document.createElement("span");
        collapsedHint.className = "composer-collapsed-hint";
        collapsedHint.textContent = "Общая мысль или @адресат для моделей";
        collapsedBar.append(openBtn, collapsedHint);
        sideCol.appendChild(collapsedBar);

        const comp = document.createElement("form");
        comp.className = "composer-card";

        const compHead = document.createElement("div");
        compHead.className = "composer-head";
        const compTitle = document.createElement("h2");
        compTitle.className = "composer-title";
        compTitle.textContent = "Написать сообщение в проект";
        const collapseBtn = document.createElement("button");
        collapseBtn.type = "button";
        collapseBtn.id = "collapseComposerBtn";
        collapseBtn.className = "composer-collapse-btn";
        collapseBtn.textContent = "Свернуть";
        compHead.append(compTitle, collapseBtn);

        const compHint = document.createElement("div");
        compHint.className = "composer-hint";
        compHint.style.marginBottom = "8px";
        const arNow = proj.active_room;
        if (arNow && arNow.ball === "operator_dev") {
          compHint.textContent = "Набери @ для выбора адресата · для снятия паузы также ответь в чате " + (proj.developer_client || "Автора");
        } else if (arNow && arNow.ball === "operator_rev") {
          compHint.textContent = "Набери @ для выбора адресата · для снятия паузы также ответь в чате " + (proj.reviewer_client || "Ревьюера");
        } else if (!arNow) {
          compHint.textContent = "Работает и во время разработки между ревью · обе модели получат сообщение в следующем ревью";
        } else {
          compHint.textContent = "Набери @ для автоподстановки · без прочтения твоего сообщения закрыть ревью или проект нельзя";
        }

        const mentionOptions = getMentionOptions(proj);
        const quickRow = document.createElement("div");
        quickRow.className = "mention-chips";
        const inputWrap = document.createElement("div");
        inputWrap.className = "composer-input-wrap";

        const ta = document.createElement("textarea");
        ta.id = "operatorMsgInput";
        ta.className = "composer-textarea";
        ta.placeholder = "Мысль по проекту для обеих моделей или @адресат... (⌘/Ctrl + Enter — отправить)";
        ta.value = curDraft;
        ta.disabled = isSending;

        openBtn.addEventListener("click", () => {
          expandedComposerRooms.add(draftKey);
          sideCol.classList.add("is-composer-expanded");
          if (!ta.disabled && !sendingMessageRooms.has(draftKey)) ta.focus();
        });
        collapseBtn.addEventListener("click", () => {
          if (!ta.value.trim() && !sendingMessageRooms.has(draftKey) && !messageErrorByRoom.get(draftKey)) {
            expandedComposerRooms.delete(draftKey);
            sideCol.classList.remove("is-composer-expanded");
          }
        });
        ta.addEventListener("focus", () => {
          expandedComposerRooms.add(draftKey);
          sideCol.classList.add("is-composer-expanded");
        });

        const menu = document.createElement("div");
        menu.id = "mentionAutocompleteMenu";
        menu.className = "mention-menu hidden";
        inputWrap.append(ta, menu);

        const compFoot = document.createElement("div");
        compFoot.className = "composer-foot";
        const leftFoot = document.createElement("div");
        const targetTag = document.createElement("div");
        targetTag.id = "composerTargetTag";
        targetTag.className = "composer-target-tag";
        const compErr = document.createElement("div");
        compErr.className = "composer-err";
        compErr.textContent = messageErrorByRoom.get(draftKey) || "";
        leftFoot.append(targetTag, compErr);

        const sendBtn = document.createElement("button");
        sendBtn.type = "submit";
        sendBtn.id = "projectSendMsgBtn";
        sendBtn.className = "composer-btn";

        function describeProjTargetFooter(targetRole) {
          const devLabel = proj.developer_client || "Автор";
          const revLabel = proj.reviewer_client || "Ревьюер";
          if (targetRole === "author") {
            return { tag: "Адресат: Автор (" + devLabel + ")", btn: "Отправить автору" };
          }
          if (targetRole === "reviewer") {
            return { tag: "Адресат: Ревьюер (" + revLabel + ")", btn: "Отправить ревьюеру" };
          }
          return { tag: "Адресат: обе модели", btn: "Отправить обоим" };
        }

        function syncProjComposerTarget() {
          const currentlySending = sendingMessageRooms.has(draftKey);
          const pendingNow = pendingMessageReqIds.get(draftKey);
          const trimmedNow = ta.value.trim();
          const tRole = (pendingNow && pendingNow.text === trimmedNow)
            ? pendingNow.targetRole
            : inferDraftTargetRole(proj, ta.value);
          const labels = describeProjTargetFooter(tRole);
          targetTag.textContent = labels.tag;
          sendBtn.textContent = currentlySending ? "Отправка..." : labels.btn;
          sendBtn.disabled = currentlySending || !trimmedNow;
        }

        let currentMatches = [];
        let currentTokenRange = null;

        function applyProjMentionOption(opt) {
          if (!opt || ta.disabled || sendingMessageRooms.has(draftKey)) return;
          const val = ta.value;
          const insertText = "@" + opt.handle + " ";
          if (currentTokenRange) {
            const nextVal = val.slice(0, currentTokenRange.start) + insertText + val.slice(currentTokenRange.end);
            const nextPos = currentTokenRange.start + insertText.length;
            ta.value = nextVal;
            draftMessages.set(draftKey, nextVal);
            ta.focus();
            if (typeof ta.setSelectionRange === "function") {
              try { ta.setSelectionRange(nextPos, nextPos); } catch (e) {}
            }
          } else {
            const prefix = (val && !/\\s$/.test(val)) ? (val + " ") : val;
            const nextVal = prefix + insertText;
            ta.value = nextVal;
            draftMessages.set(draftKey, nextVal);
            ta.focus();
            if (typeof ta.setSelectionRange === "function") {
              try { ta.setSelectionRange(nextVal.length, nextVal.length); } catch (e) {}
            }
          }
          currentMatches = [];
          currentTokenRange = null;
          menu.replaceChildren();
          menu.classList.add("hidden");
          const prevP = pendingMessageReqIds.get(draftKey);
          if (prevP && prevP.text !== ta.value.trim()) {
            pendingMessageReqIds.delete(draftKey);
          }
          syncProjComposerTarget();
        }

        function refreshProjMentionMenu() {
          const tok = findActiveMentionToken(ta.value, ta.selectionStart);
          if (!tok || ta.disabled || sendingMessageRooms.has(draftKey)) {
            currentMatches = [];
            currentTokenRange = null;
            menu.replaceChildren();
            menu.classList.add("hidden");
            return;
          }
          const matches = mentionOptions.filter((opt) => (
            !tok.query ||
            opt.handle.toLowerCase().startsWith(tok.query) ||
            opt.search.includes(tok.query)
          ));
          if (matches.length === 0) {
            currentMatches = [];
            currentTokenRange = null;
            menu.replaceChildren();
            menu.classList.add("hidden");
            return;
          }
          currentMatches = matches;
          currentTokenRange = tok;
          if (mentionMenuIndex >= matches.length) mentionMenuIndex = 0;

          menu.replaceChildren();
          matches.forEach((opt, idx) => {
            const item = document.createElement("button");
            item.type = "button";
            item.className = "mention-option" + (idx === mentionMenuIndex ? " active" : "");
            const leftSpan = document.createElement("span");
            leftSpan.className = "mention-opt-handle mono";
            leftSpan.textContent = opt.label;
            const rightSpan = document.createElement("span");
            rightSpan.className = "role-pill " + opt.pillClass;
            rightSpan.textContent = opt.desc;
            item.append(leftSpan, rightSpan);
            item.addEventListener("mousedown", (ev) => {
              ev.preventDefault();
              applyProjMentionOption(opt);
            });
            item.addEventListener("click", (ev) => {
              ev.preventDefault();
              applyProjMentionOption(opt);
            });
            menu.appendChild(item);
          });
          menu.classList.remove("hidden");
        }

        mentionOptions.forEach((opt) => {
          const chip = document.createElement("button");
          chip.type = "button";
          chip.className = "mention-chip-btn";
          chip.disabled = isSending;
          chip.textContent = opt.label + " (" + opt.desc.split(" · ")[0] + ")";
          chip.addEventListener("click", () => {
            if (ta.disabled || sendingMessageRooms.has(draftKey)) return;
            currentTokenRange = null;
            applyProjMentionOption(opt);
          });
          quickRow.appendChild(chip);
        });

        syncProjComposerTarget();

        ta.addEventListener("input", () => {
          if (ta.disabled || sendingMessageRooms.has(draftKey)) return;
          draftMessages.set(draftKey, ta.value);
          const prevP = pendingMessageReqIds.get(draftKey);
          if (prevP && prevP.text !== ta.value.trim()) {
            pendingMessageReqIds.delete(draftKey);
          }
          mentionMenuIndex = 0;
          syncProjComposerTarget();
          refreshProjMentionMenu();
        });
        ta.addEventListener("click", () => refreshProjMentionMenu());
        ta.addEventListener("keydown", (ev) => {
          if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter") {
            ev.preventDefault();
            submitProjectOperatorMessage(proj.project_id);
            return;
          }
          if (currentMatches.length > 0) {
            if (ev.key === "ArrowDown") {
              ev.preventDefault();
              mentionMenuIndex = (mentionMenuIndex + 1) % currentMatches.length;
              refreshProjMentionMenu();
              return;
            }
            if (ev.key === "ArrowUp") {
              ev.preventDefault();
              mentionMenuIndex = (mentionMenuIndex + currentMatches.length - 1) % currentMatches.length;
              refreshProjMentionMenu();
              return;
            }
            if (ev.key === "Tab" || ev.key === "Enter") {
              ev.preventDefault();
              applyProjMentionOption(currentMatches[mentionMenuIndex] || currentMatches[0]);
              return;
            }
            if (ev.key === "Escape") {
              ev.preventDefault();
              currentMatches = [];
              currentTokenRange = null;
              menu.replaceChildren();
              menu.classList.add("hidden");
              return;
            }
          }
        });
        comp.addEventListener("submit", (ev) => {
          ev.preventDefault();
          submitProjectOperatorMessage(proj.project_id);
        });

        compFoot.append(leftFoot, sendBtn);
        comp.append(compHead, compHint, quickRow, inputWrap, compFoot);
        activeMentionRefreshFn = refreshProjMentionMenu;
        sideCol.appendChild(comp);
      } else if (hasClosedUnsent) {
        sideCol.classList.add("is-composer-expanded");
        const closedCard = document.createElement("div");
        closedCard.className = "composer-card is-closed-unsent";

        const compHead = document.createElement("div");
        compHead.className = "composer-head";
        const compTitle = document.createElement("h2");
        compTitle.className = "composer-title";
        compTitle.textContent = isSending ? "Проверка доставки сообщения..." : "Неотправленный текст";
        compHead.appendChild(compTitle);

        if (!isSending) {
          const dismissBtn = document.createElement("button");
          dismissBtn.type = "button";
          dismissBtn.id = "dismissUnsentDraftBtn";
          dismissBtn.className = "composer-collapse-btn";
          dismissBtn.style.display = "inline-block";
          dismissBtn.textContent = "Скрыть";
          dismissBtn.addEventListener("click", () => {
            draftMessages.delete(draftKey);
            messageErrorByRoom.delete(draftKey);
            pendingMessageReqIds.delete(draftKey);
            expandedComposerRooms.delete(draftKey);
            render();
          });
          compHead.appendChild(dismissBtn);
        }

        const notice = document.createElement("div");
        notice.className = "closed-unsent-notice";
        notice.textContent = curErr || (
          isSending
            ? "Проект завершён во время отправки — ожидаю ответ сервера..."
            : "Проект завершён. Сообщение не отправлено."
        );

        const ta = document.createElement("textarea");
        ta.id = "operatorMsgInput";
        ta.className = "composer-textarea";
        ta.value = curDraft;
        ta.readOnly = true;

        closedCard.append(compHead, notice, ta);

        if (curDraft.trim()) {
          const foot = document.createElement("div");
          foot.className = "composer-foot";
          const hint = document.createElement("span");
          hint.className = "composer-target-tag";
          hint.textContent = "Текст доступен для выделения и копирования";
          const copyDraftBtn = document.createElement("button");
          copyDraftBtn.type = "button";
          copyDraftBtn.id = "copyUnsentDraftBtn";
          copyDraftBtn.className = "copy-btn";
          copyDraftBtn.textContent = "Копировать текст";
          copyDraftBtn.addEventListener("click", () => {
            copyTextToClipboard(curDraft, () => {
              copyDraftBtn.textContent = "Скопировано ✓";
              setTimeout(() => { copyDraftBtn.textContent = "Копировать текст"; }, 1400);
            });
          });
          foot.append(hint, copyDraftBtn);
          closedCard.appendChild(foot);
        }
        sideCol.appendChild(closedCard);
      }

      const orderDir = projectFeedOrderByProject.get(proj.project_id) === "asc" ? "asc" : "desc";
      function isLiveActiveProjectRoom(revRoom) {
        return Boolean(
          revRoom
          && !isCompleted
          && proj.active_room_id
          && revRoom.room_id === proj.active_room_id
          && revRoom.ball !== "done"
        );
      }

      const inRoomOpsByRoomId = new Map();
      const boundaryOpsByAfterRev = new Map();
      allUnifiedOps.forEach((m) => {
        if (m.room_id && reviewsByRoomId.has(m.room_id)) {
          const arr = inRoomOpsByRoomId.get(m.room_id) || [];
          arr.push(m);
          inRoomOpsByRoomId.set(m.room_id, arr);
        } else {
          const afterRev = Number(m.after_review_number || 0);
          const arr = boundaryOpsByAfterRev.get(afterRev) || [];
          arr.push(m);
          boundaryOpsByAfterRev.set(afterRev, arr);
        }
      });

      const lastRev = sortedAscReviews.length > 0 ? sortedAscReviews[sortedAscReviews.length - 1] : null;
      const hasConfirmedCompletion = Boolean(
        isCompleted
        && (proj.completed_by || proj.approved_by_reviewer === true || proj.completed_at || proj.completion_summary)
        && (!lastRev || lastRev.ball === "done")
      );
      const closedViaFinalReviewTurn = Boolean(
        hasConfirmedCompletion
        && (proj.completed_by === "reviewer" || proj.approved_by_reviewer === true)
        && lastRev
        && lastRev.is_final_review
        && isReviewerApprovedDone(lastRev)
      );
      const hasStandaloneCompletionCard = Boolean(hasConfirmedCompletion && !closedViaFinalReviewTurn);

      let selectedRoomId = selectedProjectReviewByProject.get(proj.project_id) || null;
      if (selectedRoomId && !reviews.some((r) => r.room_id === selectedRoomId)) {
        if (isHistoryComplete) {
          selectedProjectReviewByProject.delete(proj.project_id);
        }
        selectedRoomId = null;
      }

      const totalTurnsAcrossProject = sortedAscReviews.reduce(
        (acc, r) => acc + ((r.turns || []).length),
        0
      );
      const totalCommItemsCount = totalTurnsAcrossProject
        + humanOperatorMsgsCount
        + (hasStandaloneCompletionCard ? 1 : 0);

      if (reviews.length > 0) {
        const tabsBar = document.createElement("div");
        tabsBar.className = "review-tabs-bar";

        const allTabBtn = document.createElement("button");
        allTabBtn.type = "button";
        allTabBtn.id = "reviewTab_all";
        allTabBtn.className = "review-tab-btn" + (selectedRoomId === null ? " active" : "");
        allTabBtn.textContent = isHistoryComplete
          ? ("Всё общение (" + totalCommItemsCount + ")")
          : ("Всё общение (≥" + totalCommItemsCount + " · неполная история)");
        allTabBtn.addEventListener("click", () => {
          selectedProjectReviewByProject.delete(proj.project_id);
          if (window.history && typeof window.history.replaceState === "function") {
            window.history.replaceState({ selectedReviewRoomId: null }, "", window.location.pathname);
          }
          render();
        });
        tabsBar.appendChild(allTabBtn);

        reviews.forEach((revItem) => {
          const rNum = Number(revItem.review_number || 1);
          const isCurrentActive = isLiveActiveProjectRoom(revItem);
          const tabBtn = document.createElement("button");
          tabBtn.type = "button";
          tabBtn.id = "reviewTab_" + rNum;
          tabBtn.className = "review-tab-btn" + (revItem.room_id === selectedRoomId ? " active" : "");
          tabBtn.textContent = "Ревью № " + rNum + (isCurrentActive ? " (активно)" : (revItem.is_final_review ? " (финал)" : ""));
          tabBtn.addEventListener("click", () => {
            selectedProjectReviewByProject.set(proj.project_id, revItem.room_id);
            if (window.history && typeof window.history.replaceState === "function") {
              window.history.replaceState({ selectedReviewRoomId: revItem.room_id }, "", window.location.pathname);
            }
            render();
          });
          tabsBar.appendChild(tabBtn);
        });
        feedArea.appendChild(tabsBar);
      }

      function cleanSessionLabel(rawText, rNum) {
        let raw = String(rawText || "").trim();
        if (!raw) return "";
        const projTitle = String(proj.title || "").trim();
        function stripProjTitlePrefix(s) {
          if (!projTitle || !s.toLowerCase().startsWith(projTitle.toLowerCase())) return s;
          const rest = s.slice(projTitle.length);
          if (!rest) return "";
          const sepMatch = rest.match(/^(?:\\s+-\\s+|\\s*[·:—–]\\s*)/u);
          return sepMatch ? rest.slice(sepMatch[0].length).trim() : s;
        }
        raw = stripProjTitlePrefix(raw);
        if (!raw) return "";
        const leadMatch = raw.match(/^(?:ревью|сессия|review|session)\\s*(?:№|#)?\\s*(\\d+)(?:(?:\\s+-\\s+|\\s*[·:—–]\\s*)|$)/iu);
        if (leadMatch && Number(leadMatch[1]) === rNum) {
          raw = stripProjTitlePrefix(raw.slice(leadMatch[0].length).trim());
        }
        const trailMatch = raw.match(/(?:^|(?:\\s+-\\s+|\\s*[·:—–]\\s*))(?:ревью|сессия|review|session)\\s*(?:№|#)?\\s*(\\d+)\\s*$/iu);
        if (trailMatch && Number(trailMatch[1]) === rNum) {
          raw = raw.slice(0, raw.length - trailMatch[0].length).trim();
        }
        if (projTitle && raw.toLowerCase() === projTitle.toLowerCase()) {
          return "";
        }
        return raw;
      }

      function describeChapterStatusPill(revRoom) {
        if (!isLiveActiveProjectRoom(revRoom)) {
          if (isReviewerApprovedDone(revRoom)) {
            return {
              cls: "role-pill role-done",
              text: (revRoom.is_final_review ? "Финал · " : "") + "Одобрено ревьюером ✓"
            };
          }
          const turns = revRoom.turns || [];
          const lt = revRoom.latest_turn || (turns.length > 0 ? turns[turns.length - 1] : null);
          if (revRoom.ball === "done" && lt && lt.actor === "developer" && lt.action === "done") {
            return { cls: "role-pill role-op", text: "Закрыто автором" };
          }
          return {
            cls: "role-pill role-user-msg",
            text: (revRoom.is_final_review ? "Финал · " : "") + "Завершено"
          };
        }
        const bInfo = describeBall(revRoom);
        let pillCls = "role-pill role-user-msg";
        if (bInfo.tone === "tone-rev") pillCls = "role-pill role-rev";
        else if (bInfo.tone === "tone-dev") pillCls = "role-pill role-dev";
        else if (bInfo.tone === "tone-op") pillCls = "role-pill role-op";
        return {
          cls: pillCls,
          text: (revRoom.is_final_review ? "Финал · " : "") + bInfo.badge
        };
      }

      function makeLiveSessionTurnStrip(revRoom) {
        const bInfo = describeBall(revRoom);
        const ws = resolveWorkState(revRoom);
        const sub = String(revRoom.subtask || "").trim();
        const strip = document.createElement("div");
        strip.id = "liveTurnStrip_" + revRoom.room_id;
        strip.className = "live-turn-strip " + bInfo.tone;

        const left = document.createElement("div");
        left.className = "live-turn-left";
        const dot = document.createElement("span");
        dot.className = "ball-chip-dot" + (bInfo.hollowDot ? " is-hollow" : "");
        const texts = document.createElement("div");
        const titleEl = document.createElement("div");
        titleEl.className = "live-turn-title ball-chip-who";
        titleEl.textContent = bInfo.bannerTitle || bInfo.badge;
        texts.appendChild(titleEl);

        let subLine = "";
        if (revRoom.opponent_timed_out || revRoom.ball === "operator_dev" || revRoom.ball === "operator_rev") {
          subLine = bInfo.hint || "";
          if (sub) subLine = subLine ? (subLine + " · Тема: «" + sub + "»") : ("Тема: «" + sub + "»");
        } else if (ws === "in_progress") {
          if (sub) subLine = "Текущая подзадача: «" + sub + "»";
        } else {
          if (bInfo.hint) subLine = bInfo.hint;
          if (sub) subLine = subLine ? (subLine + " · Тема хода: «" + sub + "»") : ("Тема хода: «" + sub + "»");
        }
        if (subLine) {
          const subEl = document.createElement("div");
          subEl.className = "live-turn-sub ball-chip-who";
          subEl.textContent = subLine;
          texts.appendChild(subEl);
        }
        left.append(dot, texts);

        const timerEl = document.createElement("span");
        timerEl.className = "mono ball-chip-who banner-timer js-elapsed";
        timerEl.dataset.bare = "1";
        timerEl.dataset.since = String(bInfo.since || "");
        timerEl.textContent = formatDuration(bInfo.since);

        strip.append(left, timerEl);
        return strip;
      }

      function makeProjectOperatorMsgCard(m, inferCtx, devName, revName, badgePrefix) {
        const isTimeoutNotice = m.kind === "opponent_timeout";
        const tRole = m.target_role || inferDraftTargetRole(inferCtx, m.text);
        const effDev = devName || "Автор";
        const effRev = revName || "Ревьюер";
        const card = document.createElement("div");
        card.className = isTimeoutNotice ? "turn-card turn-op" : "turn-card turn-user-msg";
        const head = document.createElement("div");
        head.className = "turn-head";
        const who = document.createElement("div");
        who.className = "turn-who";
        const authorSpan = document.createElement("span");
        const pill = document.createElement("span");
        if (isTimeoutNotice) {
          if (tRole === "author") {
            authorSpan.textContent = "Сервер → Автору (" + effDev + ")";
          } else if (tRole === "reviewer") {
            authorSpan.textContent = "Сервер → Ревьюеру (" + effRev + ")";
          } else {
            authorSpan.textContent = "Сервер → Обеим моделям";
          }
          pill.className = "role-pill role-op";
          pill.textContent = "Автопроверка";
        } else if (tRole === "author") {
          authorSpan.textContent = (m.author_name || "Оператор") + " → Автору (" + effDev + ")";
          pill.className = "role-pill role-dev";
          pill.textContent = badgePrefix ? (badgePrefix + " · автору #" + m.id) : ("Сообщение автору #" + m.id);
        } else if (tRole === "reviewer") {
          authorSpan.textContent = (m.author_name || "Оператор") + " → Ревьюеру (" + effRev + ")";
          pill.className = "role-pill role-rev";
          pill.textContent = badgePrefix ? (badgePrefix + " · ревьюеру #" + m.id) : ("Сообщение ревьюеру #" + m.id);
        } else {
          authorSpan.textContent = (m.author_name || "Оператор") + " → Обеим моделям";
          pill.className = "role-pill role-user-msg";
          pill.textContent = badgePrefix ? (badgePrefix + " · общее #" + m.id) : ("Общее сообщение #" + m.id);
        }
        who.append(authorSpan, pill);
        const time = document.createElement("span");
        time.className = "turn-time mono";
        time.textContent = formatClock(m.created_at);
        head.append(who, time);
        const body = document.createElement("div");
        body.className = "user-msg-body";
        body.textContent = m.text;
        card.append(head, body);
        return card;
      }

      function makeStandaloneProjectCompletionCard() {
        const byReviewer = proj.completed_by === "reviewer" || proj.approved_by_reviewer === true;
        const byDeveloper = proj.completed_by === "developer";
        const card = document.createElement("div");
        card.id = "projectStandaloneCompletionCard";
        card.className = byReviewer ? "turn-card turn-done" : (byDeveloper ? "turn-card turn-op" : "turn-card");
        const head = document.createElement("div");
        head.className = "turn-head";
        const who = document.createElement("div");
        who.className = "turn-who";
        const whoSpan = document.createElement("span");
        const pill = document.createElement("span");
        if (byReviewer) {
          const revLabel = proj.reviewer_client ? ("Ревьюер (" + proj.reviewer_client + ")") : "Ревьюер";
          whoSpan.textContent = revLabel + " → Завершение проекта";
          pill.className = "role-pill role-done";
          pill.textContent = "Проект одобрен и закрыт между сессиями";
        } else if (byDeveloper) {
          const devLabel = proj.developer_client ? ("Автор (" + proj.developer_client + ")") : "Автор";
          whoSpan.textContent = devLabel + " → Завершение проекта";
          pill.className = "role-pill role-op";
          pill.textContent = "Проект закрыт автором без финального одобрения ревьюера";
        } else {
          whoSpan.textContent = "Завершение проекта";
          pill.className = "role-pill role-user-msg";
          pill.textContent = "Проект завершён";
        }
        who.append(whoSpan, pill);
        const time = document.createElement("span");
        time.className = "turn-time mono";
        time.textContent = formatClock(proj.completed_at || proj.updated_at);
        head.append(who, time);

        const completionBodyText = reviews.length === 0
          ? ("Проект завершён до открытия первого ревью." + (proj.completion_summary ? (" Итог: " + proj.completion_summary) : ""))
          : (proj.completion_summary || "Проект завершён между сессиями ревью.");
        const grid = makeSummaryGrid(
          "Итог завершения проекта",
          completionBodyText,
          "",
          ""
        );
        card.append(head, grid);
        return card;
      }

      function buildOrderToggleBtn() {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.id = "feedOrderToggleBtn";
        btn.className = "copy-btn";
        btn.textContent = orderDir === "asc" ? "Порядок: с начала" : "Порядок: свежие сверху";
        btn.addEventListener("click", () => {
          projectFeedOrderByProject.set(proj.project_id, orderDir === "asc" ? "desc" : "asc");
          render();
        });
        return btn;
      }

      function buildSessionTimelineNode(revRoom, turnsList, opsList, isClosedRoomCtx, syncToggleAllFn) {
        const entries = [];
        (turnsList || []).forEach((t) => {
          entries.push({ kind: "turn", anchorSeq: Number(t.seq || 0), subOrder: 0, itemOrder: Number(t.seq || 0), turn: t });
        });
        (opsList || []).forEach((m) => {
          const anchor = m.room_id ? Number(m.after_turn_seq || 0) : 0;
          entries.push({ kind: "operator_msg", anchorSeq: anchor, subOrder: 1, itemOrder: Number(m.id || 0), msg: m });
        });
        if (orderDir === "asc") {
          entries.sort((a, b) => (a.anchorSeq - b.anchorSeq) || (a.subOrder - b.subOrder) || (a.itemOrder - b.itemOrder));
        } else {
          entries.sort((a, b) => (b.anchorSeq - a.anchorSeq) || (b.subOrder - a.subOrder) || (b.itemOrder - a.itemOrder));
        }

        const effDevClient = revRoom.developer_client || (!isClosedRoomCtx ? (proj.developer_client || "") : "");
        const effRevClient = revRoom.reviewer_client || (!isClosedRoomCtx ? (proj.reviewer_client || "") : "");
        const inferCtx = { developer_client: effDevClient, reviewer_client: effRevClient };

        const timeline = document.createElement("div");
        timeline.className = "timeline";
        const showLiveStrip = isLiveActiveProjectRoom(revRoom);

        if (showLiveStrip && orderDir === "desc") {
          timeline.appendChild(makeLiveSessionTurnStrip(revRoom));
        }

        entries.forEach((entry) => {
          if (entry.kind === "operator_msg") {
            const m = entry.msg;
            const prefix = m.room_id ? "" : "Между ревью";
            timeline.appendChild(makeProjectOperatorMsgCard(m, inferCtx, effDevClient, effRevClient, prefix));
            return;
          }

          const t = entry.turn;
          const meta = describeTurnCard(revRoom, t);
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
          card.appendChild(head);
          const turnVerBarP = makeTurnVersionMetaNode(t);
          if (turnVerBarP) card.appendChild(turnVerBarP);
          const turnQBoxP = makeTurnQuestionMetaNode(t);
          if (turnQBoxP) card.appendChild(turnQBoxP);
          card.appendChild(grid);

          if (t.details) {
            const detKey = revRoom.room_id + ":" + t.seq;
            const det = document.createElement("details");
            det.className = "raw-msg";
            if (openDetailsKeys.has(detKey)) det.open = true;
            det.addEventListener("toggle", () => {
              if (det.open) openDetailsKeys.add(detKey);
              else openDetailsKeys.delete(detKey);
              if (typeof syncToggleAllFn === "function") syncToggleAllFn();
            });
            const sum = document.createElement("summary");
            sum.textContent = "Техническое сообщение для модели";
            const rawBody = document.createElement("div");
            rawBody.className = "raw-body";
            renderStructuredDetails(rawBody, t.details);
            det.append(sum, rawBody);
            card.appendChild(det);
          }
          timeline.appendChild(card);
        });

        if (showLiveStrip && orderDir === "asc") {
          timeline.appendChild(makeLiveSessionTurnStrip(revRoom));
        }

        return timeline;
      }

      function resolveBoundaryParticipants(afterRevNum) {
        const nextRev = sortedAscReviews.find((r) => Number(r.review_number || 0) > afterRevNum) || null;
        if (nextRev) {
          const nextClosed = nextRev.ball === "done" || isCompleted;
          const d = nextRev.developer_client || (!nextClosed ? (proj.developer_client || "") : "");
          const rv = nextRev.reviewer_client || (!nextClosed ? (proj.reviewer_client || "") : "");
          return { dev: d, rev: rv, ctx: { developer_client: d, reviewer_client: rv }, nextRevNum: Number(nextRev.review_number || 0) };
        }
        const dTail = proj.developer_client || "";
        const rTail = proj.reviewer_client || "";
        return { dev: dTail, rev: rTail, ctx: { developer_client: dTail, reviewer_client: rTail }, nextRevNum: null };
      }

      function makeBoundaryMessagesBlock(afterRevNum, msgsList) {
        const sortedMsgs = msgsList.slice().sort(
          (a, b) => orderDir === "asc"
            ? (Number(a.id || 0) - Number(b.id || 0))
            : (Number(b.id || 0) - Number(a.id || 0))
        );
        const pInfo = resolveBoundaryParticipants(afterRevNum);
        let headingText = "";
        let badgePrefix = "";
        if (afterRevNum <= 0) {
          headingText = pInfo.nextRevNum
            ? ("Сообщения в проект до сессии № " + pInfo.nextRevNum)
            : "Сообщения в проект до первой сессии";
          badgePrefix = "До первой сессии";
        } else if (pInfo.nextRevNum) {
          headingText = "Сообщения между сессиями № " + afterRevNum + " и № " + pInfo.nextRevNum;
          badgePrefix = "Между ревью";
        } else {
          headingText = "Сообщения в проект после сессии № " + afterRevNum;
          badgePrefix = "Между ревью";
        }
        const box = document.createElement("div");
        box.className = "comm-between-block";
        const bHead = document.createElement("div");
        bHead.className = "comm-between-head";
        bHead.textContent = headingText;
        const bTimeline = document.createElement("div");
        bTimeline.className = "timeline";
        sortedMsgs.forEach((m) => {
          bTimeline.appendChild(makeProjectOperatorMsgCard(m, pInfo.ctx, pInfo.dev, pInfo.rev, badgePrefix));
        });
        box.append(bHead, bTimeline);
        return box;
      }

      // Unified "Всё общение" mode (default when opening /p/<id>)
      if (selectedRoomId === null) {
        const visibleDetailKeys = [];
        sortedAscReviews.forEach((r) => {
          (r.turns || []).forEach((t) => {
            if (t.details) visibleDetailKeys.push(r.room_id + ":" + t.seq);
          });
        });

        function isEveryAllCommDetailOpen() {
          return visibleDetailKeys.length > 0 && visibleDetailKeys.every((k) => openDetailsKeys.has(k));
        }

        let toggleAllBtn = null;
        function syncAllCommToggleLabel() {
          if (toggleAllBtn) {
            toggleAllBtn.textContent = isEveryAllCommDetailOpen() ? "Свернуть все детали" : "Развернуть все детали";
          }
        }

        if (reviews.length > 0 || allUnifiedOpsMap.size > 0 || hasStandaloneCompletionCard) {
          const allHead = document.createElement("div");
          allHead.className = "section-head";
          const allTitle = document.createElement("h2");
          allTitle.className = "section-title";
          allTitle.style.fontSize = "15px";
          const knownReviewsCount = reviews.length;
          const expectedReviewsCount = Math.max(Number(proj.review_count || 0), knownReviewsCount);
          if (isHistoryComplete) {
            allTitle.textContent = "Всё общение проекта · сессий: " + knownReviewsCount;
          } else if (knownReviewsCount < expectedReviewsCount) {
            allTitle.textContent = "Всё общение проекта · показано сессий: " + knownReviewsCount + " из " + expectedReviewsCount + " (неполная история)";
          } else {
            allTitle.textContent = "Всё общение проекта · сессий: " + knownReviewsCount + " (неполная история)";
          }

          const allRight = document.createElement("div");
          allRight.className = "section-head-right";
          allRight.appendChild(buildOrderToggleBtn());

          if (visibleDetailKeys.length > 0) {
            toggleAllBtn = document.createElement("button");
            toggleAllBtn.type = "button";
            toggleAllBtn.id = "toggleAllDetailsBtn";
            toggleAllBtn.className = "copy-btn";
            syncAllCommToggleLabel();
            toggleAllBtn.addEventListener("click", () => {
              const collapseNow = isEveryAllCommDetailOpen();
              visibleDetailKeys.forEach((k) => {
                if (collapseNow) openDetailsKeys.delete(k);
                else openDetailsKeys.add(k);
              });
              render();
            });
            allRight.appendChild(toggleAllBtn);
          }
          allHead.append(allTitle, allRight);
          feedArea.appendChild(allHead);
        }

        const structuralBlocks = [];
        let maxAnchorRev = 0;
        sortedAscReviews.forEach((r, idx) => {
          const rNum = Number(r.review_number || (idx + 1));
          if (rNum > maxAnchorRev) maxAnchorRev = rNum;
          structuralBlocks.push({
            anchorRev: rNum,
            kindOrder: 0,
            tieIdx: idx,
            kind: "chapter",
            room: r
          });
        });
        Array.from(boundaryOpsByAfterRev.keys()).sort((a, b) => a - b).forEach((afterRev) => {
          if (afterRev > maxAnchorRev) maxAnchorRev = afterRev;
          structuralBlocks.push({
            anchorRev: afterRev,
            kindOrder: 1,
            tieIdx: afterRev,
            kind: "boundary",
            afterRev: afterRev,
            msgs: boundaryOpsByAfterRev.get(afterRev) || []
          });
        });
        if (hasStandaloneCompletionCard) {
          structuralBlocks.push({
            anchorRev: maxAnchorRev + 1,
            kindOrder: 2,
            tieIdx: 0,
            kind: "completion"
          });
        }

        structuralBlocks.sort(
          (a, b) => (a.anchorRev - b.anchorRev) || (a.kindOrder - b.kindOrder) || (a.tieIdx - b.tieIdx)
        );
        if (orderDir === "desc") {
          structuralBlocks.reverse();
        }

        if (structuralBlocks.length > 0) {
          const stack = document.createElement("div");
          stack.id = "projectUnifiedFeed";
          stack.className = "comm-chapters-stack";

          structuralBlocks.forEach((blk) => {
            if (blk.kind === "completion") {
              stack.appendChild(makeStandaloneProjectCompletionCard());
              return;
            }
            if (blk.kind === "boundary") {
              stack.appendChild(makeBoundaryMessagesBlock(blk.afterRev, blk.msgs));
              return;
            }

            const revRoom = blk.room;
            const rNum = Number(revRoom.review_number || 1);
            const isCurrentActive = isLiveActiveProjectRoom(revRoom);
            const isClosedChapter = !isCurrentActive;

            const chapter = document.createElement("section");
            chapter.id = "projectChapter_" + revRoom.room_id;
            chapter.className = "comm-chapter" + (isCurrentActive ? " is-active-chapter" : "");

            const chHead = document.createElement("div");
            chHead.className = "comm-chapter-head";

            const chLeft = document.createElement("div");
            chLeft.className = "comm-chapter-title-wrap";

            const chTitleRow = document.createElement("div");
            chTitleRow.className = "comm-chapter-title-row";
            const chH3 = document.createElement("h3");
            chH3.className = "comm-chapter-title";
            chH3.textContent = "Ревью № " + rNum + " · переходы и сообщения";
            const stPillMeta = describeChapterStatusPill(revRoom);
            const stPill = document.createElement("span");
            stPill.className = stPillMeta.cls;
            stPill.textContent = stPillMeta.text;
            chTitleRow.append(chH3, stPill);
            chLeft.appendChild(chTitleRow);

            const topic = cleanSessionLabel(revRoom.title, rNum);
            const snapStage = cleanSessionLabel(revRoom.map_snapshot && revRoom.map_snapshot.current_stage, rNum);
            const topicParts = [];
            if (topic) topicParts.push(topic);
            if (snapStage && snapStage.toLowerCase() !== topic.toLowerCase() && snapStage.toLowerCase() !== String(proj.title || "").trim().toLowerCase()) {
              topicParts.push("Этап: " + snapStage);
            }
            if (topicParts.length > 0) {
              const topicLine = document.createElement("div");
              topicLine.className = "comm-chapter-topic";
              topicLine.textContent = topicParts.join(" · ");
              chLeft.appendChild(topicLine);
            }

            const chMeta = document.createElement("div");
            chMeta.className = "comm-chapter-meta";
            const badgeRoomCtx = isCurrentActive ? revRoom : Object.assign({}, revRoom, { ball: "done" });
            makeRoleBadgesNodes(badgeRoomCtx).forEach((b) => chMeta.appendChild(b));
            const turnsCountTxt = document.createElement("span");
            const shownTurnsCount = (revRoom.turns || []).length;
            const expectedTurnsCount = Math.max(Number(revRoom.turn_count || 0), shownTurnsCount);
            turnsCountTxt.textContent = (!isHistoryComplete && shownTurnsCount < expectedTurnsCount)
              ? ("показано переходов: " + shownTurnsCount + " из " + expectedTurnsCount)
              : ("переходов: " + expectedTurnsCount);
            chMeta.appendChild(turnsCountTxt);
            chLeft.appendChild(chMeta);

            const chRight = document.createElement("div");
            chRight.className = "section-head-right";
            const directBtn = document.createElement("button");
            directBtn.type = "button";
            directBtn.className = "copy-btn";
            directBtn.textContent = "Сессия /r/" + revRoom.room_id + " →";
            directBtn.addEventListener("click", () => navigateTo(revRoom.room_id));
            chRight.appendChild(directBtn);

            chHead.append(chLeft, chRight);
            chapter.appendChild(chHead);

            const chVerStrip = makeRoomVersionStrip(revRoom);
            if (chVerStrip) chapter.appendChild(chVerStrip);
            const chFindingsBox = makeRoomFindingsBox(revRoom);
            if (chFindingsBox) chapter.appendChild(chFindingsBox);

            const roomInOps = inRoomOpsByRoomId.get(revRoom.room_id) || [];
            chapter.appendChild(
              buildSessionTimelineNode(revRoom, revRoom.turns || [], roomInOps, isClosedChapter, syncAllCommToggleLabel)
            );
            stack.appendChild(chapter);
          });

          feedArea.appendChild(stack);
        }

        if (reviews.length === 0 && !isCompleted) {
          const waitCard = document.createElement("div");
          waitCard.className = "empty-card";
          if (structuralBlocks.length > 0) {
            waitCard.style.marginTop = "14px";
          }
          const projHasPlan = projectHasPlan(proj);
          const effDevWs = resolveEffectiveProjectDevState(proj);
          const devLbl = proj.developer_client || "Автор";
          if (!proj.developer_client && effDevWs === "waiting_pickup") {
            waitCard.textContent = "Связанные сессии ревью пока не открывались — подключи чаты автора и ревьюера по постоянной ссылке /p/" + proj.project_id + ".";
          } else if (!projHasPlan) {
            waitCard.textContent = "Сессия № 1 ещё не открыта — " + devLbl + " готовит план этапов, формальную цель и целевые артефакты.";
          } else {
            waitCard.textContent = "Сессия № 1 ещё не открыта — автор (" + devLbl + ") готовит согласование формальной цели, артефактов и точек ревью по ссылке /p/" + proj.project_id + ".";
          }
          feedArea.appendChild(waitCard);
        }

        if (!showSideCol) workspace.append(headerArea, feedArea);
        else workspace.append(headerArea, sideCol, feedArea);
        root.appendChild(workspace);
        return;
      }

      // Focused single-session tab mode (when user clicked a specific session tab or linked session chip)
      const selRoom = reviews.find((r) => r.room_id === selectedRoomId) || mergeRoomForDetailView(selectedRoomId);
      if (!selRoom) {
        if (!showSideCol) workspace.append(headerArea, feedArea);
        else workspace.append(headerArea, sideCol, feedArea);
        root.appendChild(workspace);
        return;
      }

      const isLiveSelRoom = isLiveActiveProjectRoom(selRoom);
      if (Boolean(proj.active_room_id && selRoom.room_id !== proj.active_room_id)
        || (!proj.active_room_id && Number(selRoom.review_number || 0) < Number(proj.review_count || 0))) {
        const archNote = document.createElement("div");
        archNote.className = "archive-view-banner";
        archNote.textContent = "Просмотр архива Ревью № " + (selRoom.review_number || 1) + " (завершено). Карта проекта выше и форма сообщения справа относятся к текущему состоянию проекта.";
        feedArea.appendChild(archNote);
      }

      const selRevNum = Number(selRoom.review_number || 1);
      const latestReviewNum = Math.max(
        Number(proj.review_count || 0),
        lastRev ? Number(lastRev.review_number || 0) : 0,
        selRevNum
      );
      const tailAfterRevOps = [];
      if (!proj.active_room_id && latestReviewNum > 0) {
        Array.from(boundaryOpsByAfterRev.keys())
          .filter((k) => k >= latestReviewNum)
          .sort((a, b) => a - b)
          .forEach((k) => {
            (boundaryOpsByAfterRev.get(k) || []).forEach((m) => tailAfterRevOps.push(m));
          });
      }
      if (tailAfterRevOps.length > 0 && orderDir === "desc") {
        const tailBlockDesc = makeBoundaryMessagesBlock(latestReviewNum, tailAfterRevOps);
        tailBlockDesc.style.marginBottom = "14px";
        feedArea.appendChild(tailBlockDesc);
      }

      const singleTabOps = (inRoomOpsByRoomId.get(selRoom.room_id) || []).concat(
        boundaryOpsByAfterRev.get(selRevNum - 1) || []
      );
      const turns = selRoom.turns || [];
      const detailTurns = turns.filter((t) => Boolean(t.details));

      function isEveryProjDetailOpen() {
        return detailTurns.length > 0 && detailTurns.every((t) => openDetailsKeys.has(selRoom.room_id + ":" + t.seq));
      }

      const secHead = document.createElement("div");
      secHead.className = "section-head";
      const secTitle = document.createElement("h2");
      secTitle.className = "section-title";
      secTitle.style.fontSize = "15px";
      secTitle.textContent = "Ревью № " + selRevNum + " · переходы и сообщения";

      const secRight = document.createElement("div");
      secRight.className = "section-head-right";
      const roomDirectBtn = document.createElement("button");
      roomDirectBtn.type = "button";
      roomDirectBtn.className = "copy-btn";
      roomDirectBtn.textContent = "Сессия /r/" + selRoom.room_id + " →";
      roomDirectBtn.addEventListener("click", () => navigateTo(selRoom.room_id));
      secRight.appendChild(roomDirectBtn);
      secRight.appendChild(buildOrderToggleBtn());

      let toggleAllBtn = null;
      function syncProjToggleAllLabel() {
        if (toggleAllBtn) {
          toggleAllBtn.textContent = isEveryProjDetailOpen() ? "Свернуть все детали" : "Развернуть все детали";
        }
      }
      if (detailTurns.length > 0) {
        toggleAllBtn = document.createElement("button");
        toggleAllBtn.type = "button";
        toggleAllBtn.id = "toggleAllDetailsBtn";
        toggleAllBtn.className = "copy-btn";
        syncProjToggleAllLabel();
        toggleAllBtn.addEventListener("click", () => {
          const collapseNow = isEveryProjDetailOpen();
          detailTurns.forEach((t) => {
            const k = selRoom.room_id + ":" + t.seq;
            if (collapseNow) openDetailsKeys.delete(k);
            else openDetailsKeys.add(k);
          });
          render();
        });
        secRight.appendChild(toggleAllBtn);
      }
      secHead.append(secTitle, secRight);
      feedArea.appendChild(secHead);

      const selVerStrip = makeRoomVersionStrip(selRoom);
      if (selVerStrip) {
        selVerStrip.style.marginTop = "0";
        selVerStrip.style.marginBottom = "10px";
        feedArea.appendChild(selVerStrip);
      }
      const selFindingsBox = makeRoomFindingsBox(selRoom);
      if (selFindingsBox) {
        selFindingsBox.style.marginTop = "0";
        selFindingsBox.style.marginBottom = "12px";
        feedArea.appendChild(selFindingsBox);
      }

      feedArea.appendChild(
        buildSessionTimelineNode(selRoom, turns, singleTabOps, !isLiveSelRoom, syncProjToggleAllLabel)
      );
      if (tailAfterRevOps.length > 0 && orderDir === "asc") {
        const tailBlockAsc = makeBoundaryMessagesBlock(latestReviewNum, tailAfterRevOps);
        tailBlockAsc.style.marginTop = "14px";
        feedArea.appendChild(tailBlockAsc);
      }
      if (!showSideCol) workspace.append(headerArea, feedArea);
      else workspace.append(headerArea, sideCol, feedArea);
      root.appendChild(workspace);
    }

    let lastRenderedActivitySignature = "";
    function computeVisibleActivitySignature() {
      const pSig = projects.map((p) => p.project_id + ":" + resolveProjectActivityState(p)).join("|");
      const rSig = rooms.filter((r) => !r.project_id).map((r) => r.room_id + ":" + resolveRoomActivityState(r)).join("|");
      const detP = activeProjectDetail ? (activeProjectDetail.project_id + ":" + resolveProjectActivityState(activeProjectDetail)) : "";
      const detR = activeRoomDetail ? (activeRoomDetail.room_id + ":" + resolveRoomActivityState(activeRoomDetail)) : "";
      return pSig + ";;" + rSig + ";;" + detP + ";;" + detR;
    }

    function render() {
      renderTopBar();
      syncDocumentTitle();
      const root = document.getElementById("appRoot");
      if (needsLogin) {
        if (!document.getElementById("authLoginCard")) {
          root.replaceChildren();
          renderLogin(root);
        }
        return;
      }

      const prevActive = document.activeElement;
      const restoreId = (prevActive && prevActive.id && PRESERVED_FOCUS_IDS.has(prevActive.id))
        ? prevActive.id
        : null;
      const selStart = restoreId ? prevActive.selectionStart : null;
      const selEnd = restoreId ? prevActive.selectionEnd : null;

      root.replaceChildren();
      const routeProjId = currentRouteProjectId();
      const routeId = currentRouteRoomId();
      if (routeProjId) {
        renderProject(root, routeProjId);
      } else if (routeId) {
        renderRoom(root, routeId);
      } else {
        renderOverview(root);
      }
      if (restoreId) {
        const nextInput = document.getElementById(restoreId);
        if (nextInput && !nextInput.disabled) {
          nextInput.focus();
          if (typeof nextInput.setSelectionRange === "function" && selStart !== null && selEnd !== null) {
            try { nextInput.setSelectionRange(selStart, selEnd); } catch (e) {}
          }
          if (restoreId === "operatorMsgInput" && typeof activeMentionRefreshFn === "function") {
            activeMentionRefreshFn();
          }
        }
      }
      lastRenderedActivitySignature = computeVisibleActivitySignature();
    }

    async function loadRoomDetail(roomId) {
      const reqId = (roomReqCounterById.get(roomId) || 0) + 1;
      roomReqCounterById.set(roomId, reqId);
      try {
        const resp = await fetch("/api/rooms/" + encodeURIComponent(roomId));
        if (currentRouteRoomId() !== roomId || reqId !== roomReqCounterById.get(roomId)) {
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
        if (currentRouteRoomId() !== roomId || reqId !== roomReqCounterById.get(roomId)) {
          return;
        }
        if (data && data.room) {
          copyOrStampServerTime(data.room, data.room, null);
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
        if (currentRouteRoomId() !== roomId || reqId !== roomReqCounterById.get(roomId)) {
          return;
        }
        historyLoadError = "ошибка сети";
        render();
      }
    }

    async function loadProjectDetail(projectId) {
      const reqId = (projectReqCounterById.get(projectId) || 0) + 1;
      projectReqCounterById.set(projectId, reqId);
      loadingProjectDetailIds.add(projectId);
      try {
        const resp = await fetch("/api/projects/" + encodeURIComponent(projectId));
        if (currentRouteProjectId() !== projectId || reqId !== projectReqCounterById.get(projectId)) {
          return;
        }
        if (resp.status === 401) {
          needsLogin = true;
          render();
          return;
        }
        if (resp.status === 404) {
          if (!projects.some((p) => p.project_id === projectId)) {
            activeProjectMissing = true;
          } else {
            projectLoadError = "HTTP 404";
          }
          render();
          return;
        }
        if (!resp.ok) {
          projectLoadError = "HTTP " + resp.status;
          render();
          return;
        }
        const data = await resp.json();
        if (currentRouteProjectId() !== projectId || reqId !== projectReqCounterById.get(projectId)) {
          return;
        }
        if (data && data.project) {
          const incomingCompleted = Boolean(data.project.status === "completed" || data.project.phase === "completed");
          if (incomingCompleted) {
            knownCompletedProjectIds.add(projectId);
          }
          const sanitizedProj = copyOrStampServerTime(
            applyIrreversibleProjectCompletion(data.project, activeProjectDetail),
            data.project,
            activeProjectDetail
          );
          upsertProjectSummary(sanitizedProj);
          const curSeq = activeProjectDetail && activeProjectDetail.project_id === projectId
            ? Number(activeProjectDetail.event_seq || 0)
            : 0;
          const gotSeq = Number(sanitizedProj.event_seq || 0);
          if (!activeProjectDetail || activeProjectDetail.project_id !== projectId || gotSeq >= curSeq) {
            activeProjectDetail = sanitizedProj;
          }
          const latestKnown = projects.find((p) => p.project_id === projectId);
          const latestSeq = latestKnown ? Number(latestKnown.event_seq || 0) : 0;
          const caughtUpNow = isDetailCaughtUpToProject(activeProjectDetail, mergeProjectForDetailView(projectId));
          const shouldAutoCatchUp = Boolean(
            latestKnown
            && latestSeq > gotSeq
            && !caughtUpNow
            && catchUpRetrySeqByProject.get(projectId) !== latestSeq
          );
          if (
            (!latestKnown || gotSeq >= latestSeq || caughtUpNow)
            && (!knownCompletedProjectIds.has(projectId) || incomingCompleted)
          ) {
            projectLoadError = "";
            catchUpRetrySeqByProject.delete(projectId);
          } else if (!shouldAutoCatchUp && latestKnown && latestSeq > gotSeq && !caughtUpNow) {
            projectLoadError = "ответ отстаёт от потока событий";
          }
          activeProjectMissing = false;
          render();
          // If SSE already advanced `projects` ahead of a delayed GET response, trigger one bounded catch-up GET for that seq:
          if (shouldAutoCatchUp) {
            catchUpRetrySeqByProject.set(projectId, latestSeq);
            loadProjectDetail(projectId);
          }
        }
      } catch (e) {
        if (currentRouteProjectId() !== projectId || reqId !== projectReqCounterById.get(projectId)) {
          return;
        }
        projectLoadError = "ошибка сети";
        render();
      } finally {
        if (reqId === projectReqCounterById.get(projectId)) {
          loadingProjectDetailIds.delete(projectId);
        }
      }
    }

    function setSseIndicator(online) {
      const pill = document.getElementById("ssePill");
      const txt = document.getElementById("sseText");
      if (online) {
        pill.classList.remove("offline");
        pill.title = "Поток событий SSE подключён";
        txt.textContent = "На связи";
      } else {
        pill.classList.add("offline");
        pill.title = "Переподключение к потоку событий SSE...";
        txt.textContent = "Переподключение";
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
          (payload.projects || []).forEach((item) => upsertProjectSummary(item));
          render();
          const pid = currentRouteProjectId();
          const rid = currentRouteRoomId();
          if (pid) loadProjectDetail(pid);
          else if (rid) loadRoomDetail(rid);
        } catch (e) {}
      });

      es.addEventListener("room_update", (ev) => {
        setSseIndicator(true);
        try {
          const payload = JSON.parse(ev.data);
          if (payload.room) {
            upsertRoomSummary(payload.room);
          }
          if (payload.project) {
            upsertProjectSummary(payload.project);
          }
          if (payload.room || payload.project) {
            render();
            const pid = currentRouteProjectId();
            const rid = currentRouteRoomId();
            if (pid && payload.project && pid === payload.project.project_id) {
              const caughtUpOnPresence = Boolean(
                payload.event_type === "cli_presence"
                && !projectLoadError
                && isDetailCaughtUpToProject(activeProjectDetail, mergeProjectForDetailView(pid))
              );
              if (!caughtUpOnPresence) {
                loadProjectDetail(pid);
              }
            } else if (rid && payload.room && rid === payload.room.room_id) {
              loadRoomDetail(rid);
            }
          }
        } catch (e) {}
      });

      es.addEventListener("presence_sync", (ev) => {
        setSseIndicator(true);
        try {
          const payload = JSON.parse(ev.data);
          let changed = false;
          const syncNow = (typeof payload.server_now === "number" && payload.server_now > 0)
            ? payload.server_now
            : null;
          const recvSec = Date.now() / 1000;
          function refreshObjClock(obj) {
            if (!obj || typeof obj !== "object" || syncNow === null) return;
            obj.server_now = syncNow;
            setObjectClientReceivedSec(obj, recvSec);
          }
          if (syncNow !== null) {
            rooms.forEach((r) => refreshObjClock(r));
            if (activeRoomDetail) refreshObjClock(activeRoomDetail);
            projects.forEach((p) => {
              refreshObjClock(p);
              if (p && p.active_room) refreshObjClock(p.active_room);
            });
            if (activeProjectDetail) {
              refreshObjClock(activeProjectDetail);
              if (activeProjectDetail.active_room) refreshObjClock(activeProjectDetail.active_room);
            }
          }
          (payload.projects || []).forEach((item) => {
            if (!item || !item.project_id) return;
            const aConn = Boolean(item.cli_author_connected);
            const rConn = Boolean(item.cli_reviewer_connected);
            const idx = projects.findIndex((p) => p.project_id === item.project_id);
            if (idx >= 0) {
              const cur = projects[idx];
              if (Boolean(cur.cli_author_connected) !== aConn || Boolean(cur.cli_reviewer_connected) !== rConn) {
                projects[idx] = copyOrStampServerTime(
                  Object.assign({}, cur, {
                    cli_author_connected: aConn,
                    cli_reviewer_connected: rConn
                  }),
                  null,
                  cur
                );
                changed = true;
              }
            }
            if (activeProjectDetail && activeProjectDetail.project_id === item.project_id) {
              if (
                Boolean(activeProjectDetail.cli_author_connected) !== aConn
                || Boolean(activeProjectDetail.cli_reviewer_connected) !== rConn
              ) {
                activeProjectDetail = copyOrStampServerTime(
                  Object.assign({}, activeProjectDetail, {
                    cli_author_connected: aConn,
                    cli_reviewer_connected: rConn
                  }),
                  null,
                  activeProjectDetail
                );
                changed = true;
              }
            }
          });
          (payload.rooms || []).forEach((item) => {
            if (!item || !item.room_id) return;
            const aConn = Boolean(item.cli_author_connected);
            const rConn = Boolean(item.cli_reviewer_connected);
            const rIdx = rooms.findIndex((r) => r.room_id === item.room_id);
            if (rIdx >= 0) {
              const curR = rooms[rIdx];
              if (Boolean(curR.cli_author_connected) !== aConn || Boolean(curR.cli_reviewer_connected) !== rConn) {
                rooms[rIdx] = copyOrStampServerTime(
                  Object.assign({}, curR, {
                    cli_author_connected: aConn,
                    cli_reviewer_connected: rConn
                  }),
                  null,
                  curR
                );
                changed = true;
              }
            }
            if (activeRoomDetail && activeRoomDetail.room_id === item.room_id) {
              if (
                Boolean(activeRoomDetail.cli_author_connected) !== aConn
                || Boolean(activeRoomDetail.cli_reviewer_connected) !== rConn
              ) {
                activeRoomDetail = copyOrStampServerTime(
                  Object.assign({}, activeRoomDetail, {
                    cli_author_connected: aConn,
                    cli_reviewer_connected: rConn
                  }),
                  null,
                  activeRoomDetail
                );
                changed = true;
              }
            }
            projects.forEach((p, pIdx) => {
              if (p && p.active_room && p.active_room.room_id === item.room_id) {
                const ar = p.active_room;
                if (Boolean(ar.cli_author_connected) !== aConn || Boolean(ar.cli_reviewer_connected) !== rConn) {
                  const nextAr = copyOrStampServerTime(
                    Object.assign({}, ar, {
                      cli_author_connected: aConn,
                      cli_reviewer_connected: rConn
                    }),
                    null,
                    ar
                  );
                  projects[pIdx] = copyOrStampServerTime(
                    Object.assign({}, p, { active_room: nextAr }),
                    null,
                    p
                  );
                  changed = true;
                }
              }
            });
            if (activeProjectDetail && activeProjectDetail.active_room && activeProjectDetail.active_room.room_id === item.room_id) {
              const dar = activeProjectDetail.active_room;
              if (Boolean(dar.cli_author_connected) !== aConn || Boolean(dar.cli_reviewer_connected) !== rConn) {
                const nextDar = copyOrStampServerTime(
                  Object.assign({}, dar, {
                    cli_author_connected: aConn,
                    cli_reviewer_connected: rConn
                  }),
                  null,
                  dar
                );
                activeProjectDetail = copyOrStampServerTime(
                  Object.assign({}, activeProjectDetail, { active_room: nextDar }),
                  null,
                  activeProjectDetail
                );
                changed = true;
              }
            }
          });
          if (changed || computeVisibleActivitySignature() !== lastRenderedActivitySignature) {
            render();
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
            document.getElementById("sseText").textContent = "Ожидает входа";
            render();
            return;
          }
        }
      } catch (e) {}

      needsLogin = false;
      loadTelegramStatus();
      connectEventStream();
      const pid = currentRouteProjectId();
      const rid = currentRouteRoomId();
      if (pid) loadProjectDetail(pid);
      else if (rid) loadRoomDetail(rid);
      else render();
    }

    setInterval(() => {
      document.querySelectorAll(".js-elapsed").forEach((el) => {
        const since = parseFloat(el.dataset.since || "0");
        if (!since) return;
        const formatted = formatDuration(since);
        el.textContent = el.dataset.bare === "1" ? formatted : ("(" + formatted + ")");
      });
      if (!needsLogin) {
        const nextActSig = computeVisibleActivitySignature();
        if (lastRenderedActivitySignature && nextActSig !== lastRenderedActivitySignature) {
          const ae = document.activeElement;
          const isTyping = Boolean(ae && (ae.tagName === "TEXTAREA" || ae.tagName === "INPUT"));
          if (!isTyping) {
            render();
          }
        } else if (!lastRenderedActivitySignature) {
          lastRenderedActivitySignature = nextActSig;
        }
        if (
          telegramAdminState
          && telegramAdminState.enabled
          && telegramAdminState.configured
          && (!telegramAdminState.chat_locked || !telegramAdminState.owner_user_id)
          && !currentRouteProjectId()
          && !currentRouteRoomId()
          && Date.now() - lastTelegramPollMs >= 10000
        ) {
          loadTelegramStatus();
        }
      }
    }, 1000);

    document.getElementById("homeBtn").addEventListener("click", () => navigateToScreen("projects"));
    const topNavProj = document.getElementById("navProjectsScreenBtn");
    if (topNavProj) topNavProj.addEventListener("click", () => navigateToScreen("projects"));
    const topNavSess = document.getElementById("navSessionsScreenBtn");
    if (topNavSess) topNavSess.addEventListener("click", () => navigateToScreen("sessions"));
    boot();
  </script>
</body>
</html>
"""
