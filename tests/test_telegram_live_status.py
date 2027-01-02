"""Tests for honest activity states, operator pause wakeup, Telegram live status board, and CLI sync."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from ops.github_auto_deploy import (
    ensure_telegram_cli_installed,
    ensure_telegram_config_permissions,
    run_deploy_cycle,
)
from tests.helpers import SwappableServerHarness, commit_files, run_git
from xreview import cli
from xreview.client import ListenTimeoutError, ReviewClient
from xreview.store import ReviewStore
from xreview.telegram_notify import (
    MAX_TELEGRAM_HTML_CHARS,
    TelegramStatusWorker,
    _telegram_visible_len,
    compose_finalized_old_message_html,
    compose_full_telegram_html,
    parse_telegram_config_file,
    render_alert_header_html,
    render_live_board_section_html,
    resolve_trusted_base_url,
)
from xreview.ui import DASHBOARD_HTML


class _MockTelegramBotBackend:
    """Sandbox-safe Telegram Bot API mock supporting both file-IPC CLI stub and optional HTTP mode."""

    def __init__(self, tmp_dir: Path) -> None:
        self.tmp_dir = tmp_dir
        self.state_file = tmp_dir / "tg_mock_state.json"
        self.lock_file = tmp_dir / "tg_mock_state.lock"
        self._write_initial_state()
        self._http_server: _MockTelegramBotApiHttpServer | None = None
        real_override = os.environ.get("XREVIEW_TEST_REAL_TELEGRAM_BIN", "").strip()
        if real_override and Path(real_override).is_file() and os.access(real_override, os.X_OK):
            self._http_server = _MockTelegramBotApiHttpServer(self)
            self.cli_bin = Path(real_override)
        else:
            self.cli_bin = _write_file_ipc_telegram_cli(tmp_dir, self.state_file, self.lock_file)

    def _write_initial_state(self) -> None:
        init = {
            "calls": [],
            "updates": [],
            "next_message_id": 100,
            "fail_edit_message_ids": {},
            "fail_send_chat_ids": {},
            "fail_next_send": None,
            "fail_get_updates": None,
            "fail_chat_photo": False,
        }
        self.state_file.write_text(json.dumps(init), encoding="utf-8")

    def _mutate(self, fn: Any) -> Any:
        import fcntl

        with self.lock_file.open("a+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            res = fn(data)
            self.state_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            return res

    @property
    def calls(self) -> list[dict[str, Any]]:
        return self._mutate(lambda d: list(d["calls"]))

    def push_updates(self, items: list[dict[str, Any]]) -> None:
        def _add(d: dict[str, Any]) -> None:
            d["updates"].extend(items)

        self._mutate(_add)

    def set_fail_edit(
        self,
        message_id: int,
        status_code: int,
        description: str,
        retry_after: int | None = None,
    ) -> None:
        def _set(d: dict[str, Any]) -> None:
            d["fail_edit_message_ids"][str(int(message_id))] = [
                int(status_code),
                str(description),
                int(retry_after) if retry_after is not None else None,
            ]

        self._mutate(_set)

    def set_fail_get_updates(
        self,
        status_code: int,
        description: str,
        retry_after: int | None = None,
    ) -> None:
        def _set(d: dict[str, Any]) -> None:
            d["fail_get_updates"] = [
                int(status_code),
                str(description),
                int(retry_after) if retry_after is not None else None,
            ]

        self._mutate(_set)

    def set_fail_send_chat(
        self,
        chat_id: str,
        status_code: int,
        description: str,
        retry_after: int | None = None,
    ) -> None:
        def _set(d: dict[str, Any]) -> None:
            d["fail_send_chat_ids"][str(chat_id)] = [
                int(status_code),
                str(description),
                int(retry_after) if retry_after is not None else None,
            ]

        self._mutate(_set)

    def clear_fail_send_chat(self, chat_id: str) -> None:
        def _clr(d: dict[str, Any]) -> None:
            d["fail_send_chat_ids"].pop(str(chat_id), None)

        self._mutate(_clr)

    def clear_fail_edit(self, message_id: int) -> None:
        def _clr(d: dict[str, Any]) -> None:
            d["fail_edit_message_ids"].pop(str(int(message_id)), None)

        self._mutate(_clr)

    def handle_api_call(
        self,
        bot_segment: str,
        api_method: str,
        fields: dict[str, str],
    ) -> tuple[int, dict[str, Any]]:
        def _apply(d: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            d["calls"].append(
                {
                    "bot_segment": bot_segment,
                    "method": api_method,
                    "fields": dict(fields),
                }
            )
            if api_method == "getUpdates":
                if d.get("fail_get_updates"):
                    entry_u = d["fail_get_updates"]
                    d["fail_get_updates"] = None
                    code_u, desc_u = int(entry_u[0]), str(entry_u[1])
                    ra_u = entry_u[2] if len(entry_u) > 2 else None
                    err_u: dict[str, Any] = {
                        "ok": False,
                        "error_code": code_u,
                        "description": desc_u,
                    }
                    if ra_u is not None:
                        err_u["parameters"] = {"retry_after": int(ra_u)}
                    return code_u, err_u
                offset_raw = (fields.get("offset") or "0").strip()
                offset = int(offset_raw) if offset_raw.lstrip("-").isdigit() else 0
                allowed = json.loads(fields.get("allowed_updates") or "[]")
                visible = [
                    u for u in d["updates"]
                    if int(u["update_id"]) >= offset and (not allowed or any(kind in u for kind in allowed))
                ]
                d["updates"] = visible
                return 200, {"ok": True, "result": list(visible)}
            if api_method == "sendMessage":
                target_cid = str(fields.get("chat_id", ""))
                if target_cid in d.get("fail_send_chat_ids", {}):
                    entry_sc = d["fail_send_chat_ids"][target_cid]
                    code_sc, desc_sc = int(entry_sc[0]), str(entry_sc[1])
                    ra_sc = entry_sc[2] if len(entry_sc) > 2 else None
                    err_sc: dict[str, Any] = {
                        "ok": False,
                        "error_code": code_sc,
                        "description": desc_sc,
                    }
                    if ra_sc is not None:
                        err_sc["parameters"] = {"retry_after": int(ra_sc)}
                    return code_sc, err_sc
                if d.get("fail_next_send"):
                    entry_s = d["fail_next_send"]
                    d["fail_next_send"] = None
                    code, desc = int(entry_s[0]), str(entry_s[1])
                    ra_s = entry_s[2] if len(entry_s) > 2 else None
                    err_s: dict[str, Any] = {"ok": False, "error_code": code, "description": desc}
                    if ra_s is not None:
                        err_s["parameters"] = {"retry_after": int(ra_s)}
                    return code, err_s
                d["next_message_id"] = int(d["next_message_id"]) + 1
                mid = int(d["next_message_id"])
                return (
                    200,
                    {
                        "ok": True,
                        "result": {
                            "message_id": mid,
                            "chat": {"id": fields.get("chat_id", "")},
                            "text": fields.get("text", ""),
                        },
                    },
                )
            if api_method == "editMessageText":
                mid_str = str(int(fields.get("message_id") or "0"))
                if mid_str in d["fail_edit_message_ids"]:
                    entry_e = d["fail_edit_message_ids"][mid_str]
                    code, desc = int(entry_e[0]), str(entry_e[1])
                    ra_e = entry_e[2] if len(entry_e) > 2 else None
                    err_e: dict[str, Any] = {"ok": False, "error_code": code, "description": desc}
                    if ra_e is not None:
                        err_e["parameters"] = {"retry_after": int(ra_e)}
                    return code, err_e
                return (
                    200,
                    {
                        "ok": True,
                        "result": {
                            "message_id": int(mid_str),
                            "chat": {"id": fields.get("chat_id", "")},
                            "text": fields.get("text", ""),
                        },
                    },
                )
            if api_method in ("setMyProfilePhoto", "answerCallbackQuery"):
                return 200, {"ok": True, "result": True}
            if api_method == "setChatPhoto":
                if d.get("fail_chat_photo"):
                    return (
                        400,
                        {
                            "ok": False,
                            "error_code": 400,
                            "description": "Bad Request: not enough rights to change chat photo",
                        },
                    )
                return 200, {"ok": True, "result": True}
            return 404, {"ok": False, "error_code": 404, "description": "Unknown method"}

        return self._mutate(_apply)

    def extra_conf_lines(self) -> str:
        if self._http_server is not None:
            return f'URL="{self._http_server.bot_url_prefix}"\n'
        return ""

    def close(self) -> None:
        if self._http_server is not None:
            self._http_server.close()


class _MockTelegramBotApiHttpServer:
    """HTTP wrapper around _MockTelegramBotBackend when testing real telegram.sh + curl outside sandbox."""

    def __init__(self, backend: _MockTelegramBotBackend) -> None:
        self._backend = backend

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self._dispatch()

            def do_POST(self) -> None:
                self._dispatch()

            def _dispatch(self) -> None:
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""
                ctype = self.headers.get("Content-Type", "")
                fields = _MockTelegramBotApiHttpServer._parse_body_fields(ctype, raw_body, query)
                parts = [p for p in parsed.path.split("/") if p]
                bot_seg = parts[0] if parts else ""
                api_method = parts[1] if len(parts) > 1 else ""
                status_code, resp_obj = backend.handle_api_call(bot_seg, api_method, fields)
                encoded = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.daemon_threads = True
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def bot_url_prefix(self) -> str:
        return f"http://127.0.0.1:{self.port}/bot"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)

    @staticmethod
    def _parse_body_fields(
        content_type: str,
        raw_body: bytes,
        query: dict[str, list[str]],
    ) -> dict[str, str]:
        out: dict[str, str] = {k: v[0] for k, v in query.items() if v}
        if "multipart/form-data" in content_type and "boundary=" in content_type:
            boundary = content_type.split("boundary=", 1)[1].split(";", 1)[0].strip().strip('"')
            delim = ("--" + boundary).encode("utf-8")
            for part in raw_body.split(delim):
                part = part.strip(b"\r\n")
                if not part or part == b"--" or b"\r\n\r\n" not in part:
                    continue
                head_bytes, val_bytes = part.split(b"\r\n\r\n", 1)
                head_str = head_bytes.decode("utf-8", errors="replace")
                if 'name="' not in head_str:
                    continue
                field_name = head_str.split('name="', 1)[1].split('"', 1)[0]
                if 'filename="' in head_str:
                    fn = head_str.split('filename="', 1)[1].split('"', 1)[0]
                    out[field_name] = f"<file:{fn}:{len(val_bytes)}>"
                else:
                    out[field_name] = val_bytes.decode("utf-8", errors="replace")
        elif "application/x-www-form-urlencoded" in content_type:
            for k, vals in parse_qs(raw_body.decode("utf-8", errors="replace")).items():
                if vals:
                    out[k] = vals[0]
        return out


def _write_file_ipc_telegram_cli(tmp_dir: Path, state_file: Path, lock_file: Path) -> Path:
    stub_path = tmp_dir / "portable-telegram-cli"
    stub_code = textwrap.dedent(
        f"""\
        #!/usr/bin/env python3
        import fcntl
        import json
        import pathlib
        import shlex
        import sys

        STATE_FILE = pathlib.Path({str(state_file)!r})
        LOCK_FILE = pathlib.Path({str(lock_file)!r})

        cfg_file = ""
        chats = []
        edit_target = ""
        print_id = False
        parse_mode = ""
        disable_preview = False
        disable_notif = False
        updates_mode = False
        updates_offset = ""
        updates_timeout = ""
        avatar_file = ""
        reply_markup = ""
        callback_id = ""
        pos = []

        argv = sys.argv[1:]
        i = 0
        while i < len(argv):
            a = argv[i]
            if a == "-g":
                cfg_file = argv[i + 1]; i += 2
            elif a == "-c":
                chats.append(argv[i + 1]); i += 2
            elif a == "-e":
                edit_target = argv[i + 1]; i += 2
            elif a == "-I":
                print_id = True; i += 1
            elif a == "-H":
                parse_mode = "HTML"; i += 1
            elif a == "-D":
                disable_preview = True; i += 1
            elif a == "-N":
                disable_notif = True; i += 1
            elif a == "-u":
                updates_mode = True; i += 1
            elif a == "-o":
                updates_offset = argv[i + 1]; i += 2
            elif a == "-w":
                updates_timeout = argv[i + 1]; i += 2
            elif a == "-A":
                avatar_file = argv[i + 1]; i += 2
            elif a == "-K":
                reply_markup = argv[i + 1]; i += 2
            elif a == "-Q":
                callback_id = argv[i + 1]; i += 2
            elif a == "--":
                pos.extend(argv[i + 1:])
                break
            else:
                pos.append(a); i += 1

        if not cfg_file or not pathlib.Path(cfg_file).is_file():
            sys.stderr.write("missing config\\n")
            sys.exit(1)

        token = ""
        cfg_chats = []
        for raw in pathlib.Path(cfg_file).read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            parts = shlex.split(v)
            val = parts[0] if parts else ""
            if k in ("TELEGRAM_TOKEN", "TOKEN"):
                token = val
            elif k == "TELEGRAM_CHAT" and val:
                cfg_chats = val.split()
        if not chats:
            chats = cfg_chats

        def call_api(api_method, fields):
            with LOCK_FILE.open("a+", encoding="utf-8") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                d["calls"].append({{"bot_segment": "bot" + token, "method": api_method, "fields": dict(fields)}})
                code = 200
                resp = {{"ok": True, "result": True}}
                if api_method == "getUpdates":
                    if d.get("fail_get_updates"):
                        eu = d["fail_get_updates"]
                        d["fail_get_updates"] = None
                        c0, desc0 = int(eu[0]), str(eu[1])
                        ra0 = eu[2] if len(eu) > 2 else None
                        code, resp = c0, {{"ok": False, "error_code": c0, "description": desc0}}
                        if ra0 is not None:
                            resp["parameters"] = {{"retry_after": int(ra0)}}
                    else:
                        off_s = (fields.get("offset") or "0").strip()
                        off = int(off_s) if off_s.lstrip("-").isdigit() else 0
                        vis = [u for u in d["updates"] if int(u["update_id"]) >= off]
                        d["updates"] = vis
                        resp = {{"ok": True, "result": list(vis)}}
                elif api_method == "sendMessage":
                    tcid = str(fields.get("chat_id", ""))
                    if tcid in d.get("fail_send_chat_ids", {{}}):
                        esc = d["fail_send_chat_ids"][tcid]
                        c0, desc0 = int(esc[0]), str(esc[1])
                        ra0 = esc[2] if len(esc) > 2 else None
                        code, resp = c0, {{"ok": False, "error_code": c0, "description": desc0}}
                        if ra0 is not None:
                            resp["parameters"] = {{"retry_after": int(ra0)}}
                    elif d.get("fail_next_send"):
                        es = d["fail_next_send"]
                        d["fail_next_send"] = None
                        c0, desc0 = int(es[0]), str(es[1])
                        ra0 = es[2] if len(es) > 2 else None
                        code, resp = c0, {{"ok": False, "error_code": c0, "description": desc0}}
                        if ra0 is not None:
                            resp["parameters"] = {{"retry_after": int(ra0)}}
                    else:
                        d["next_message_id"] = int(d["next_message_id"]) + 1
                        mid = int(d["next_message_id"])
                        resp = {{"ok": True, "result": {{"message_id": mid, "chat": {{"id": fields.get("chat_id", "")}}, "text": fields.get("text", "")}}}}
                elif api_method == "editMessageText":
                    ms = str(int(fields.get("message_id") or "0"))
                    if ms in d["fail_edit_message_ids"]:
                        ee = d["fail_edit_message_ids"][ms]
                        c0, desc0 = int(ee[0]), str(ee[1])
                        ra0 = ee[2] if len(ee) > 2 else None
                        code, resp = c0, {{"ok": False, "error_code": c0, "description": desc0}}
                        if ra0 is not None:
                            resp["parameters"] = {{"retry_after": int(ra0)}}
                    else:
                        resp = {{"ok": True, "result": {{"message_id": int(ms), "chat": {{"id": fields.get("chat_id", "")}}, "text": fields.get("text", "")}}}}
                elif api_method == "setChatPhoto" and d.get("fail_chat_photo"):
                    code, resp = 400, {{"ok": False, "error_code": 400, "description": "Bad Request: not enough rights"}}
                STATE_FILE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
                return code, resp

        def fmt_err(prefix, code, data):
            ra = (data.get("parameters") or {{}}).get("retry_after")
            suffix = f" (retry_after={{ra}})" if ra is not None else ""
            return f"{{prefix}} ({{code}}): {{data.get('description')}}{{suffix}}\\n"

        if updates_mode:
            f = {{}}
            if updates_offset:
                f["offset"] = updates_offset
            if updates_timeout:
                f["timeout"] = updates_timeout
            code, data = call_api("getUpdates", f)
            if not data.get("ok"):
                sys.stderr.write(fmt_err("getUpdates failed", code, data))
                sys.exit(1)
            print(json.dumps(data))
            sys.exit(0)

        if avatar_file:
            if not pathlib.Path(avatar_file).is_file():
                sys.stderr.write("missing avatar\\n")
                sys.exit(1)
            if chats:
                code, data = call_api("setChatPhoto", {{"chat_id": chats[0], "photo": avatar_file}})
            else:
                code, data = call_api("setMyProfilePhoto", {{"photo": avatar_file}})
            if not data.get("ok"):
                sys.stderr.write(f"avatar failed: {{data.get('description')}}\\n")
                sys.exit(1)
            sys.exit(0)

        text = sys.stdin.read() if (not pos or pos == ["-"]) else " ".join(pos)
        if callback_id:
            f = {{"callback_query_id": callback_id}}
            if text:
                f["text"] = text
            code, data = call_api("answerCallbackQuery", f)
            sys.exit(0 if data.get("ok") else 1)
        if edit_target:
            cid, mid = edit_target.rsplit(":", 1)
            f = {{"chat_id": cid, "message_id": mid, "text": text}}
            if reply_markup:
                f["reply_markup"] = reply_markup
            if parse_mode:
                f["parse_mode"] = parse_mode
            code, data = call_api("editMessageText", f)
            if not data.get("ok"):
                desc = str(data.get("description") or "")
                if code == 400 and "message is not modified" in desc.lower():
                    if print_id:
                        print(f"msgid {{cid}} {{mid}}")
                    sys.exit(0)
                sys.stderr.write(fmt_err("edit failed", code, data))
                sys.exit(1)
            if print_id:
                print(f"msgid {{cid}} {{data['result']['message_id']}}")
            sys.exit(0)

        if not chats:
            sys.stderr.write("no chat\\n")
            sys.exit(1)
        cid = chats[0]
        f = {{"chat_id": cid, "text": text}}
        if reply_markup:
            f["reply_markup"] = reply_markup
        if parse_mode:
            f["parse_mode"] = parse_mode
        if disable_notif:
            f["disable_notification"] = "true"
        code, data = call_api("sendMessage", f)
        if not data.get("ok"):
            sys.stderr.write(fmt_err("send failed", code, data))
            sys.exit(1)
        if print_id:
            print(f"msgid {{cid}} {{data['result']['message_id']}}")
        sys.exit(0)
        """
    )
    stub_path.write_text(stub_code, encoding="utf-8")
    stub_path.chmod(0o755)
    return stub_path


class TelegramDecisionButtonTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        tmp = Path(temp.name)
        self.api = _MockTelegramBotBackend(tmp)
        self.addCleanup(self.api.close)
        self.harness = SwappableServerHarness(tmp / "buttons.db")
        self.addCleanup(self.harness.close)
        self.client = self.harness.client()
        conf = tmp / "telegram.conf"
        conf.write_text(
            'TELEGRAM_TOKEN="777050:SYNTHETIC_TOK_BUTTONS"\n'
            'TELEGRAM_CHAT="555050"\n'
            + self.api.extra_conf_lines(),
            encoding="utf-8",
        )
        self.worker = TelegramStatusWorker(
            self.harness.store, config_path=conf, telegram_bin=self.api.cli_bin,
            min_edit_interval_sec=0, poll_timeout_sec=0,
        )

    def _ask(self, room_id: str) -> int:
        self.client.create_room(
            room_id=room_id, title="Отчёт за неделю",
            initial_turn={
                "action": "ask_operator",
                "summary_primary": "Какие данные включить?",
                "summary_next": "Подготовлю отчёт.",
                "options": ["Итоги", "Итоги и графики"],
            },
        )
        self.assertTrue(self.worker.run_outbound_step())
        state = self.harness.store.get_or_init_telegram_bot_state("777050")
        return int(state["active_message_id"])

    @staticmethod
    def _tap(update_id: int, mid: int, data: str, *, sender: int = 555050) -> dict[str, Any]:
        return {
            "update_id": update_id,
            "callback_query": {
                "id": str(update_id),
                "from": {"id": sender, "is_bot": False},
                "message": {
                    "message_id": mid,
                    "date": 1_700_000_000,
                    "from": {"id": 777050, "is_bot": True},
                    "chat": {"id": 555050, "type": "private"},
                },
                "data": data,
            },
        }

    def _reply(self, update_id: int, mid: int, text: str) -> None:
        self.api.push_updates([{
            "update_id": update_id,
            "message": {
                "message_id": 200 + update_id,
                "from": {"id": 555050, "is_bot": False},
                "chat": {"id": 555050, "type": "private"},
                "reply_to_message": {"message_id": mid},
                "text": text,
            },
        }])
        self.assertEqual(self.worker.run_inbound_step(), 1)

    def _calls(self, method: str) -> list[dict[str, str]]:
        return [call["fields"] for call in self.api.calls if call["method"] == method]

    def test_board_refresh_preserves_the_buttons_on_an_open_question(self) -> None:
        mid = self._ask("report")
        keyboard = json.loads(self._calls("sendMessage")[-1]["reply_markup"])["inline_keyboard"]
        self.assertEqual([[b["callback_data"] for b in row] for row in keyboard], [
            ["xr:report:1:1"], ["xr:report:1:2"],
        ])
        self.assertIn("Итоги и графики", keyboard[1][0]["text"])
        self.client.create_project(title="Обновление", goal="Обновить отчёт", remaining_items=["Отчёт"])
        self.assertTrue(self.worker.run_outbound_step())
        edit = self._calls("editMessageText")[-1]
        self.assertEqual(int(edit["message_id"]), mid)
        self.assertEqual(json.loads(edit["reply_markup"])["inline_keyboard"], keyboard)

    def test_long_room_id_uses_reply_when_button_data_exceeds_64_bytes(self) -> None:
        self._ask("a" * 64)
        fields = self._calls("sendMessage")[-1]
        self.assertNotIn("reply_markup", fields)
        self.assertIn("номером 1–2", fields["text"])

    def test_rejected_taps_are_acknowledged_without_answering_either_question(self) -> None:
        first = self._ask("first")
        second = self._ask("second")
        self.api.push_updates([
            self._tap(1, first, "xr:first:1:1", sender=555051),
            self._tap(2, second, "xr:first:1:1"),
            self._tap(3, first, "xr:first:2:1"),
            self._tap(4, first, "xr:first:1:3"),
        ])
        self.assertEqual(self.worker.run_inbound_step(), 4)
        self.assertEqual(self.client.get_room("first")["operator_messages"], [])
        self.assertEqual(self.client.get_room("second")["operator_messages"], [])
        self.assertCountEqual(
            [call["callback_query_id"] for call in self._calls("answerCallbackQuery")],
            ["1", "2", "3", "4"],
        )

    def test_double_tap_records_only_the_first_choice(self) -> None:
        mid = self._ask("report")
        self.api.push_updates([self._tap(1, mid, "xr:report:1:2"), self._tap(2, mid, "xr:report:1:1")])
        self.assertEqual(self.worker.run_inbound_step(), 2)
        room = self.client.get_room("report")
        self.assertTrue(room["operator_answered"])
        self.assertEqual([msg["text"] for msg in room["operator_messages"]], ["Выбран вариант 2: Итоги и графики"])
        self.assertEqual([call["callback_query_id"] for call in self._calls("answerCallbackQuery")], ["1", "2"])

    def test_button_choice_removes_keyboard_but_keeps_reply_open_for_comments(self) -> None:
        mid = self._ask("report")
        self.api.push_updates([self._tap(1, mid, "xr:report:1:2")])
        self.assertEqual(self.worker.run_inbound_step(), 1)
        self.worker.run_outbound_step()
        edit = self._calls("editMessageText")[-1]
        self.assertEqual(int(edit["message_id"]), mid)
        self.assertEqual(json.loads(edit["reply_markup"])["inline_keyboard"], [])
        self.assertIn("Выбран вариант 2", edit["text"])
        self.assertIn("Итоги и графики", edit["text"])
        self.assertNotIn("Нажми", edit["text"])

        self._reply(2, mid, "За последние семь дней")
        messages = self.client.get_room("report")["operator_messages"]
        self.assertEqual(
            [msg["text"] for msg in messages],
            ["Выбран вариант 2: Итоги и графики", "За последние семь дней"],
        )

    def test_reply_to_previous_question_clears_its_buttons_and_rejects_a_late_tap(self) -> None:
        first = self._ask("first")
        self._ask("second")
        before = self._calls("editMessageText")[-1]
        self.assertEqual(int(before["message_id"]), first)
        self.assertTrue(json.loads(before["reply_markup"])["inline_keyboard"])
        self._reply(1, first, "1) Только за пятницу")
        self.worker.run_outbound_step()
        edits = [edit for edit in self._calls("editMessageText") if int(edit["message_id"]) == first]
        self.assertEqual(json.loads(edits[-1]["reply_markup"])["inline_keyboard"], [])
        self.assertIn("Выбран вариант 1", edits[-1]["text"])
        self.api.push_updates([self._tap(2, first, "xr:first:1:2")])
        self.assertEqual(self.worker.run_inbound_step(), 1)
        messages = self.client.get_room("first")["operator_messages"]
        self.assertEqual(len(messages), 1)
        self.assertIn("Только за пятницу", messages[0]["text"])
        self.assertEqual(self.client.get_room("second")["operator_messages"], [])


class TelegramAndHonestStatusTest(unittest.TestCase):
    def _run_cli_with_harness(
        self,
        harness: SwappableServerHarness,
        cfg_dir: Path,
        argv: list[str],
    ) -> tuple[int, list[dict[str, Any]]]:
        def _make_client(
            base_url: str = "http://127.0.0.1:8765",
            token: str | None = None,
        ) -> ReviewClient:
            cli_obj = harness.client(token=token)
            cli_obj.base_url = base_url.rstrip("/")
            return cli_obj

        buf = io.StringIO()
        env_patch = {
            "XREVIEW_CONFIG_DIR": str(cfg_dir),
            "XREVIEW_STATE_DIR": str(cfg_dir / "state"),
            "XREVIEW_SERVER": "http://127.0.0.1:8765",
            "XREVIEW_DISABLE_AUTO_UPDATE": "1",
        }
        with (
            patch.dict(os.environ, env_patch, clear=False),
            patch("xreview.cli.ReviewClient", side_effect=_make_client),
            patch("sys.stdout", buf),
        ):
            rc = cli.main(argv)
        raw = buf.getvalue().strip()
        docs: list[dict[str, Any]] = []
        dec = json.JSONDecoder()
        idx = 0
        while idx < len(raw):
            while idx < len(raw) and raw[idx].isspace():
                idx += 1
            if idx >= len(raw):
                break
            obj, next_idx = dec.raw_decode(raw, idx)
            docs.append(obj)
            idx = next_idx
        return rc, docs

    def test_honest_join_leaves_ball_waiting_pickup_and_activity_clock_untouched_until_real_progress(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            now = [10_000.0]
            harness = SwappableServerHarness(tmp / "honest.db", clock=lambda: now[0])
            base_url = "http://127.0.0.1:8765"
            try:
                c = harness.client()
                created = c.create_project(
                    title="Honest Ball Check",
                    goal="Differentiate waiting_pickup from working.",
                    developer_client="Antigravity",
                    remaining_items=["Step 1"],
                    initial_turn={
                        "summary_primary": "Opened Review #1.",
                        "summary_next": "Reviewer inspects plan.",
                    },
                )
                pid = created["project_id"]
                rid = created["active_room"]["room_id"]
                self.assertEqual(created["activity_state"], "waiting_pickup")
                self.assertEqual(created["active_room"]["work_state"], "handed_off")
                self.assertEqual(created["last_activity_at"], 10_000.0)

                # 120s pass; bare CLI `join` registers Codex without claiming or resetting activity clock.
                now[0] = 10_120.0
                rc_j, docs_j = self._run_cli_with_harness(
                    harness,
                    tmp / "cfg-rev",
                    ["join", f"{base_url}/p/{pid}", "--client", "Codex", "--role", "reviewer"],
                )
                self.assertEqual(rc_j, 0)
                self.assertEqual(docs_j[-1]["activity_state"], "waiting_pickup")
                room_after_join = c.get_room(rid)
                self.assertEqual(room_after_join["work_state"], "handed_off")
                self.assertEqual(room_after_join["activity_state"], "waiting_pickup")
                self.assertEqual(room_after_join["last_activity_at"], 10_000.0)

                # Explicit `progress` claims the turn and advances `last_activity_at`.
                now[0] = 10_150.0
                prog_pf = tmp / "prog.json"
                prog_pf.write_text(
                    json.dumps(
                        {
                            "room": f"{base_url}/r/{rid}",
                            "role": "reviewer",
                            "expected_seq": 1,
                            "subtask": "Проверяю переходы статусов waiting_pickup -> working",
                        }
                    ),
                    encoding="utf-8",
                )
                rc_p, _ = self._run_cli_with_harness(
                    harness,
                    tmp / "cfg-rev",
                    ["progress", "--payload-file", str(prog_pf)],
                )
                self.assertEqual(rc_p, 0)
                room_after_prog = c.get_room(rid)
                self.assertEqual(room_after_prog["work_state"], "in_progress")
                self.assertEqual(room_after_prog["activity_state"], "working")
                self.assertEqual(room_after_prog["last_activity_at"], 10_150.0)
            finally:
                harness.close()

    def test_project_developing_phase_starts_waiting_pickup_after_done_and_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            now = [20_000.0]
            harness = SwappableServerHarness(tmp / "dev_phase.db", clock=lambda: now[0])
            try:
                c = harness.client()
                proj = c.create_project(
                    title="Developing States",
                    goal="Verify intermediate done and resume start in waiting_pickup.",
                    developer_client="Antigravity",
                    remaining_items=["Stage 1", "Stage 2"],
                    initial_turn={
                        "summary_primary": "Plan ready.",
                        "summary_next": "Approve Stage 1.",
                    },
                )
                pid = proj["project_id"]
                rid = proj["active_room"]["room_id"]
                c.join_project(pid, client_name="Codex", role="reviewer", claim=True)

                now[0] = 20_060.0
                c.send_turn(
                    rid,
                    actor="reviewer",
                    expected_turn_seq=1,
                    action="done",
                    summary_primary="Stage 1 approved.",
                    summary_next="Author develops Stage 2.",
                )
                after_done = c.get_project(pid)
                self.assertEqual(after_done["phase"], "developing")
                self.assertEqual(after_done["dev_work_state"], "waiting_pickup")
                self.assertEqual(after_done["activity_state"], "waiting_pickup")
                self.assertEqual(after_done["ball_holder"], "author")

                # Author sends real progress -> working.
                now[0] = 20_100.0
                working = c.update_project_progress(
                    pid,
                    actor="author",
                    expected_state_version=after_done["state_version"],
                    current_stage="Implementing Stage 2",
                )["project"]
                self.assertEqual(working["dev_work_state"], "working")
                self.assertEqual(working["activity_state"], "working")
                self.assertEqual(working["last_activity_at"], 20_100.0)

                # Operator pauses and resumes -> starts back in waiting_pickup until author reports progress.
                now[0] = 20_200.0
                paused = c.pause_project(pid, reason="Lunch")["project"]
                self.assertEqual(paused["activity_state"], "paused")

                now[0] = 20_500.0
                resumed = c.resume_project(pid)["project"]
                self.assertEqual(resumed["phase"], "developing")
                self.assertEqual(resumed["dev_work_state"], "waiting_pickup")
                self.assertEqual(resumed["activity_state"], "waiting_pickup")
            finally:
                harness.close()

    def test_project_waiting_external_holds_listen_and_reconnect_catches_prior_operator_message(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            harness = SwappableServerHarness(tmp / "wait_ext.db")
            try:
                c = harness.client()
                proj = c.create_project(
                    title="External Wait Reconnect",
                    goal="Ensure waiting_external wakes on operator message across reconnects.",
                    developer_client="Antigravity",
                    remaining_items=["Deploy check"],
                )
                pid = proj["project_id"]

                parked = c.update_project_progress(
                    pid,
                    actor="author",
                    expected_state_version=proj["state_version"],
                    current_stage="Waiting for hardware bench feedback",
                    wait_external=True,
                )["project"]
                self.assertEqual(parked["dev_work_state"], "waiting_external")
                self.assertEqual(parked["activity_state"], "listening_idle")
                self.assertFalse(parked["external_wait_answered"])

                # While unanswered, author's listen holds rather than returning immediately.
                with self.assertRaises(ListenTimeoutError):
                    c.listen_for_project(pid, role="author", overall_timeout_sec=0.12)

                # A message addressed solely to reviewer does NOT release author's waiting_external hold.
                c.send_project_operator_message(
                    pid,
                    text="Reviewer-only reminder",
                    target_role="reviewer",
                )
                with self.assertRaises(ListenTimeoutError):
                    c.listen_for_project(pid, role="author", overall_timeout_sec=0.12)

                # Operator posts a message for author BEFORE author's listen reconnects.
                c.send_project_operator_message(
                    pid,
                    text="Bench passed — continue to final review.",
                    target_role="author",
                )
                snap_after_msg = c.get_project(pid)
                self.assertTrue(snap_after_msg["external_wait_answered"])
                self.assertEqual(snap_after_msg["activity_state"], "waiting_pickup")

                # Reconnecting listen wakes immediately without missing the earlier message.
                woke = c.listen_for_project(pid, role="author", overall_timeout_sec=1.0)
                self.assertTrue(woke["project"]["external_wait_answered"])
            finally:
                harness.close()

    def test_dynamic_stalled_activity_state_crosses_threshold_without_db_writes_and_ui_updates_live_on_timer(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            now = [50_000.0]
            harness = SwappableServerHarness(tmp / "stall.db", clock=lambda: now[0])
            harness.store.stall_threshold_sec = 60.0
            try:
                c = harness.client()
                proj = c.create_project(
                    title="Stall Timer Project",
                    goal="Detect stalled tasks dynamically.",
                    developer_client="Antigravity",
                    remaining_items=["Work item"],
                )
                pid = proj["project_id"]
                working = c.update_project_progress(
                    pid,
                    actor="author",
                    expected_state_version=proj["state_version"],
                    current_stage="Running migration",
                )["project"]
                self.assertEqual(working["activity_state"], "working")
                seq_before = working["event_seq"]

                now[0] = 50_065.0
                stalled = c.get_project(pid)
                self.assertEqual(stalled["activity_state"], "stalled")
                self.assertEqual(stalled["event_seq"], seq_before)

                now[0] = 50_070.0
                recovered = c.update_project_progress(
                    pid,
                    actor="author",
                    expected_state_version=stalled["state_version"],
                    current_stage="Migration finished",
                )["project"]
                self.assertEqual(recovered["activity_state"], "working")
            finally:
                harness.close()

            # Verify Web UI JS automatically transitions "В работе" -> "Замерло" on timer tick without reload.
            node_bin = shutil.which("node")
            if node_bin is not None:
                script_start = DASHBOARD_HTML.index("<script>") + len("<script>")
                script_end = DASHBOARD_HTML.rindex("</script>")
                ui_js_path = tmp / "ui.js"
                ui_js_path.write_text(DASHBOARD_HTML[script_start:script_end], encoding="utf-8")

                probe_js = tmp / "probe_stall_timer.js"
                probe_js.write_text(
                    textwrap.dedent(
                        """\
                        const fs = require("fs");
                        const vm = require("vm");
                        const assert = require("assert");

                        const uiCode = fs.readFileSync(process.argv[2], "utf8");
                        let fakeNowMs = 1_000_000_000;
                        class FakeDate extends Date {
                          static now() { return fakeNowMs; }
                        }

                        class Element {
                          constructor(tag) {
                            this.tagName = tag.toUpperCase();
                            this.className = "";
                            this._text = "";
                            this.children = [];
                            this.dataset = {};
                            this.style = {};
                            this.listeners = {};
                            const self = this;
                            this.classList = {
                              add(c) { self.className = (self.className + " " + c).trim(); },
                              remove(c) { self.className = self.className.split(/\\s+/).filter(x => x && x !== c).join(" "); }
                            };
                          }
                          set textContent(v) { this._text = String(v ?? ""); this.children = []; }
                          get textContent() {
                            return this._text + this.children.map(c => c.textContent).join(" ");
                          }
                          append(...ns) { for (const n of ns) this.children.push(n); }
                          appendChild(n) { this.children.push(n); return n; }
                          replaceChildren(...ns) { this.children = [...ns]; this._text = ""; }
                          addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
                        }

                        const byId = {
                          homeBtn: new Element("button"),
                          topCountTag: new Element("span"),
                          topRoomRoles: new Element("span"),
                          ssePill: new Element("span"),
                          sseText: new Element("span"),
                          appRoot: new Element("main"),
                        };
                        let activeES = null;
                        const intervalCbs = [];
                        class FakeEventSource {
                          constructor(url) { this.url = url; this.handlers = {}; activeES = this; }
                          addEventListener(t, fn) { (this.handlers[t] = this.handlers[t] || []).push(fn); }
                          emit(t, obj) { for (const fn of (this.handlers[t] || [])) fn({ data: JSON.stringify(obj) }); }
                          close() {}
                        }
                        const sandbox = {
                          window: { location: { pathname: "/", origin: "http://example.test:8765" }, history: { pushState() {} }, addEventListener() {} },
                          document: {
                            title: "",
                            body: new Element("body"),
                            activeElement: null,
                            createElement(t) { return new Element(t); },
                            getElementById(id) { return byId[id] || null; },
                            querySelectorAll() { return []; },
                          },
                          navigator: { clipboard: { async writeText() {} } },
                          EventSource: FakeEventSource,
                          fetch: async (url) => ({ ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } }),
                          setInterval: (fn) => { intervalCbs.push(fn); return intervalCbs.length; },
                          setTimeout: () => 1,
                          Date: FakeDate,
                          Number, String, Boolean, Object, Array, Set, Math, JSON, encodeURIComponent,
                        };
                        vm.createContext(sandbox);
                        vm.runInContext(uiCode, sandbox);

                        (async () => {
                          await new Promise(r => setTimeout(r, 10));
                          activeES.emit("snapshot", {
                            event_seq: 1,
                            rooms: [],
                            projects: [{
                              project_id: "p-live",
                              title: "Live Stall Check",
                              goal: "Check UI timer transition",
                              status: "active",
                              phase: "developing",
                              dev_work_state: "working",
                              activity_state: "working",
                              ball_holder: "author",
                              developer_client: "Antigravity",
                              reviewer_client: "Codex",
                              state_version: 1,
                              review_count: 0,
                              event_seq: 1,
                              updated_at: 1000,
                              last_activity_at: 1000,
                              server_now: 1000,
                              stall_threshold_sec: 60,
                              done_items: [],
                              remaining_items: ["Step 1"],
                            }]
                          });
                          assert(byId.appRoot.textContent.includes("В работе"), "Initial state must render В работе");
                          assert(!byId.appRoot.textContent.includes("Замерло"), "Must not be stalled initially");

                          fakeNowMs += 65_000;
                          for (const cb of intervalCbs) cb();
                          assert(byId.appRoot.textContent.includes("Замерло"), "Timer tick must flip badge to Замерло without reload");
                        })().catch(err => { console.error(err); process.exit(1); });
                        """
                    ),
                    encoding="utf-8",
                )
                proc = subprocess.run(
                    [node_bin, str(probe_js), str(ui_js_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_ask_operator_wakes_both_author_and_reviewer_across_cli_commands_and_resets_on_new_question(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            harness = SwappableServerHarness(tmp / "ask_wake.db")
            base_url = "http://127.0.0.1:8765"
            try:
                c = harness.client()

                # 1) `start --listen` with `action: "ask_operator"` by Author on a project:
                # ignores reviewer-only messages, wakes when author/both message arrives.
                start_pf = tmp / "start_ask.json"
                start_pf.write_text(
                    json.dumps(
                        {
                            "title": "Question Wakeup Project",
                            "goal": "Wake waiting model on operator answer.",
                            "client": "Antigravity",
                            "remaining_items": ["Step 1"],
                            "action": "ask_operator",
                            "summary": "Выбрать стратегию хранения кеша?",
                            "next": "Ответьте номером 1 или 2.",
                            "options": ["SQLite WAL таблица", "In-memory LRU"],
                            "recommendation": "Вариант 1 — переживает рестарт сервиса.",
                            "listen": True,
                            "claim": False,
                            "timeout": 4.0,
                        }
                    ),
                    encoding="utf-8",
                )
                start_res: dict[str, Any] = {}

                def _run_start_listen() -> None:
                    rc, docs = self._run_cli_with_harness(
                        harness,
                        tmp / "cfg-auth",
                        ["start", "--payload-file", str(start_pf)],
                    )
                    start_res["rc"] = rc
                    start_res["docs"] = docs

                t_start = threading.Thread(target=_run_start_listen, daemon=True)
                t_start.start()

                # Wait until project is created and paused on operator_dev.
                pid = ""
                rid = ""
                for _ in range(40):
                    projs = c.list_projects()
                    if projs:
                        pid = projs[0]["project_id"]
                        rid = projs[0]["active_room"]["room_id"]
                        break
                    time.sleep(0.05)
                self.assertTrue(pid and rid)
                r_init = c.get_room(rid)
                self.assertEqual(r_init["ball"], "operator_dev")
                self.assertFalse(r_init["operator_answered"])
                self.assertEqual(
                    r_init["latest_turn"]["options"],
                    ["SQLite WAL таблица", "In-memory LRU"],
                )

                # Message to reviewer must NOT wake author.
                c.send_operator_message(rid, text="Note for reviewer only", target_role="reviewer")
                time.sleep(0.15)
                self.assertTrue(t_start.is_alive())

                # Message to author (plus idempotent replay with same request_id) wakes start --listen!
                c.send_operator_message(
                    rid,
                    text="Берём вариант 1 (SQLite WAL).",
                    target_role="author",
                    request_id="op-ans-1",
                )
                c.send_operator_message(
                    rid,
                    text="Берём вариант 1 (SQLite WAL).",
                    target_role="author",
                    request_id="op-ans-1",
                )
                t_start.join(timeout=3.0)
                self.assertFalse(t_start.is_alive())
                self.assertEqual(start_res["rc"], 0)
                self.assertEqual(start_res["docs"][-1]["event"], "ball_ready")
                self.assertTrue(start_res["docs"][-1]["room"]["operator_answered"])

                # Author resumes and hands Turn #2 to Reviewer.
                c.send_turn(
                    rid,
                    actor="author",
                    expected_turn_seq=1,
                    seen_operator_msg_id=2,
                    action="review",
                    summary_primary="Implemented SQLite WAL cache.",
                    summary_next="Reviewer verifies Turn #2.",
                )
                c.join_project(pid, client_name="Codex", role="reviewer", claim=False)

                # 2) Reviewer runs `send --listen` with `action: "ask_operator"` (`operator_rev`):
                # verifies operator_answered resets to False on the new question turn, and wakes reviewer on answer!
                send_rev_pf = tmp / "send_rev_ask.json"
                send_rev_pf.write_text(
                    json.dumps(
                        {
                            "project": f"{base_url}/p/{pid}",
                            "room_id": rid,
                            "role": "reviewer",
                            "expected_seq": 2,
                            "seen_operator_msg_id": 2,
                            "action": "ask_operator",
                            "summary": "Разрешить ли TTL 7 дней вместо 24 часов?",
                            "next": "Подтвердите TTL.",
                            "options": ["Оставить 24 часа", "Увеличить до 7 дней"],
                            "recommendation": "Вариант 1 (24 часа).",
                            "listen": True,
                            "claim": False,
                            "timeout": 4.0,
                        }
                    ),
                    encoding="utf-8",
                )
                rev_res: dict[str, Any] = {}

                def _run_rev_send_listen() -> None:
                    rc, docs = self._run_cli_with_harness(
                        harness,
                        tmp / "cfg-rev",
                        ["send", "--payload-file", str(send_rev_pf)],
                    )
                    rev_res["rc"] = rc
                    rev_res["docs"] = docs

                t_rev = threading.Thread(target=_run_rev_send_listen, daemon=True)
                t_rev.start()
                for _ in range(40):
                    if c.get_room(rid)["ball"] == "operator_rev":
                        break
                    time.sleep(0.05)
                r_rev_q = c.get_room(rid)
                self.assertEqual(r_rev_q["ball"], "operator_rev")
                self.assertFalse(r_rev_q["operator_answered"])

                # Message to author must NOT wake reviewer.
                c.send_operator_message(rid, text="Author note", target_role="author")
                time.sleep(0.15)
                self.assertTrue(t_rev.is_alive())

                # Message to `both` wakes reviewer!
                c.send_operator_message(rid, text="Оставляем 24 часа.", target_role="both")
                t_rev.join(timeout=3.0)
                self.assertFalse(t_rev.is_alive())
                self.assertEqual(rev_res["rc"], 0)
                self.assertEqual(rev_res["docs"][-1]["event"], "ball_ready")
                self.assertTrue(rev_res["docs"][-1]["room"]["operator_answered"])

                # 3) Fast answer BEFORE standalone `listen` connects returns `ball_ready` immediately!
                solo = c.create_room(
                    title="Fast Answer Standalone",
                    developer_client="Antigravity",
                    initial_turn={
                        "action": "ask_operator",
                        "summary_primary": "Нужен ли dry-run флаг?",
                        "summary_next": "Да / Нет",
                    },
                )
                c.send_operator_message(solo["room_id"], text="Да, добавь --dry-run.")
                rc_fast, docs_fast = self._run_cli_with_harness(
                    harness,
                    tmp / "cfg-fast",
                    [
                        "listen",
                        "--room",
                        f"{base_url}/r/{solo['room_id']}",
                        "--role",
                        "author",
                        "--timeout",
                        "1.5",
                    ],
                )
                self.assertEqual(rc_fast, 0)
                self.assertEqual(docs_fast[-1]["event"], "ball_ready")
            finally:
                harness.close()

    def test_telegram_worker_autodiscovers_owner_locks_channel_migration_and_syncs_bot_and_channel_avatars(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            mock_api = _MockTelegramBotBackend(tmp)
            harness = SwappableServerHarness(tmp / "tg_disc.db")
            try:
                tg_bin = mock_api.cli_bin
                avatar_file = tmp / "avatar.jpg"
                avatar_file.write_bytes(b"\xff\xd8\xff\xe0synthetic-jpeg-avatar")
                conf_file = tmp / "telegram.conf"
                conf_file.write_text(
                    f'TELEGRAM_TOKEN="777001:SYNTHETIC_BOT_TOKEN_ABC"\n{mock_api.extra_conf_lines()}',
                    encoding="utf-8",
                )
                harness.app.telegram_config_path = conf_file
                c = harness.client()
                secret_proj = c.create_project(
                    title="Confidential Project Title",
                    goal="Never leak before explicit owner confirmation.",
                    developer_client="Antigravity",
                    remaining_items=["Step 1"],
                )
                pid = secret_proj["project_id"]

                # 1) Unconfirmed stranger sends /start -> recorded ONLY as pending candidate;
                # zero project data sent, zero setChatPhoto!
                mock_api.push_updates(
                    [
                        {
                            "update_id": 10,
                            "message": {
                                "message_id": 1,
                                "from": {"id": 999000, "is_bot": False, "first_name": "Stranger"},
                                "chat": {"id": 999000, "type": "private", "first_name": "Stranger"},
                                "text": "/start",
                            },
                        }
                    ]
                )

                worker = TelegramStatusWorker(
                    harness.store,
                    config_path=conf_file,
                    telegram_bin=tg_bin,
                    avatar_path=avatar_file,
                    base_url_provider=lambda: "http://review.example.test:8765",
                    min_edit_interval_sec=0.0,
                    poll_timeout_sec=0,
                )
                self.assertFalse(worker.run_outbound_step(ignore_debounce=True))
                self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 1)
                self.assertFalse(worker.run_outbound_step(ignore_debounce=True))

                state_unbound = harness.store.get_or_init_telegram_bot_state("777001")
                self.assertFalse(state_unbound["chat_locked"])
                self.assertEqual(state_unbound["chat_id"], "")
                self.assertEqual(state_unbound["owner_user_id"], "")
                self.assertEqual(
                    [x for x in mock_api.calls if x["method"] in ("sendMessage", "setChatPhoto")],
                    [],
                )

                # Admin endpoint exposes pair_code and pending candidate.
                resp_tg = harness.app.dispatch("GET", "/api/telegram", {"Host": "127.0.0.1:8765"})
                self.assertEqual(resp_tg.status, 200)
                tg_admin = json.loads(resp_tg.body.decode("utf-8"))["telegram"]
                self.assertFalse(tg_admin["chat_locked"])
                pair_code = tg_admin["pair_code"]
                self.assertTrue(pair_code)
                self.assertEqual(len(tg_admin["pending_candidates"]), 1)
                self.assertEqual(tg_admin["pending_candidates"][0]["chat_id"], "999000")

                # 2) Owner (user_id=555111) pairs via one-time `/bind <pair_code>` -> locks owner + chat,
                # rotates pair_code, clears candidates, sets bot avatar, and delivers initial board!
                mock_api.push_updates(
                    [
                        {
                            "update_id": 11,
                            "message": {
                                "message_id": 2,
                                "from": {"id": 555111, "is_bot": False, "first_name": "Owner"},
                                "chat": {"id": 555111, "type": "private", "first_name": "Owner"},
                                "text": f"/bind {pair_code}",
                            },
                        }
                    ]
                )
                self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 1)
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))

                state1 = harness.store.get_or_init_telegram_bot_state("777001")
                self.assertEqual(state1["chat_id"], "555111")
                self.assertEqual(state1["owner_user_id"], "555111")
                self.assertTrue(state1["chat_locked"])
                self.assertNotEqual(state1["pair_code"], pair_code)
                self.assertEqual(harness.store.list_telegram_pending_candidates("777001"), [])
                methods_phase1 = [call["method"] for call in mock_api.calls]
                self.assertIn("setMyProfilePhoto", methods_phase1)
                self.assertNotIn("setChatPhoto", methods_phase1)
                self.assertIn("sendMessage", methods_phase1)

                # 3) Stranger OR owner editing admin rights (`my_chat_member` administrator -> administrator)
                # in a side group/channel MUST NOT hijack the already-confirmed destination chat!
                # Instead, explicit `/bind <new_code>` inside `-100555777` switches destination while preserving owner!
                mock_api.push_updates(
                    [
                        {
                            "update_id": 12,
                            "my_chat_member": {
                                "from": {"id": 999999, "is_bot": False},
                                "chat": {"id": -100888999, "type": "channel"},
                                "new_chat_member": {"status": "administrator"},
                            },
                        },
                        {
                            "update_id": 13,
                            "my_chat_member": {
                                "from": {"id": 555111, "is_bot": False},
                                "chat": {"id": -100999111, "type": "supergroup", "title": "Side Group"},
                                "old_chat_member": {"status": "administrator"},
                                "new_chat_member": {"status": "administrator"},
                            },
                        },
                    ]
                )
                self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 2)
                state_no_hijack = harness.store.get_or_init_telegram_bot_state("777001")
                self.assertEqual(state_no_hijack["chat_id"], "555111")
                self.assertEqual(state_no_hijack["owner_user_id"], "555111")

                # Explicit `/bind <code2>` posted in channel `-100555777` switches board to `-100555777` and keeps owner `555111`.
                code2 = state_no_hijack["pair_code"]
                mock_api.push_updates(
                    [
                        {
                            "update_id": 14,
                            "channel_post": {
                                "message_id": 50,
                                "chat": {"id": -100555777, "type": "channel", "title": "Main Channel"},
                                "text": f"/bind {code2}",
                            },
                        }
                    ]
                )
                self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 1)
                state2 = harness.store.get_or_init_telegram_bot_state("777001")
                self.assertEqual(state2["chat_id"], "-100555777")
                self.assertEqual(state2["owner_user_id"], "555111")
                self.assertIsNone(state2["active_message_id"])

                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                chat_photo_calls = [call for call in mock_api.calls if call["method"] == "setChatPhoto"]
                self.assertEqual(len(chat_photo_calls), 1)
                self.assertEqual(chat_photo_calls[0]["fields"]["chat_id"], "-100555777")
                chan_sends = [
                    call
                    for call in mock_api.calls
                    if call["method"] == "sendMessage" and call["fields"].get("chat_id") == "-100555777"
                ]
                self.assertEqual(len(chan_sends), 1)

                # 3b) Also verify REVERSE binding order on a fresh bot_id ("777099"):
                # anonymous channel `/bind` FIRST -> locks channel `-100333444`, then private DM `/bind` SECOND ->
                # confirms `owner_user_id="555111"` WITHOUT overwriting `chat_id="-100333444"`!
                st_rev_init = harness.store.get_or_init_telegram_bot_state("777099")
                out_ch_first = harness.store.process_telegram_inbound_update(
                    bot_id="777099",
                    allowed_chat_id="",
                    update_id=1,
                    update_obj={
                        "update_id": 1,
                        "channel_post": {
                            "message_id": 1,
                            "chat": {"id": -100333444, "type": "channel", "title": "Ops Channel"},
                            "text": f"/bind {st_rev_init['pair_code']}",
                        },
                    },
                )
                self.assertEqual(out_ch_first["chat_id"], "-100333444")
                self.assertEqual(out_ch_first["owner_user_id"], "")
                st_rev_mid = harness.store.get_or_init_telegram_bot_state("777099")
                out_dm_second = harness.store.process_telegram_inbound_update(
                    bot_id="777099",
                    allowed_chat_id="-100333444",
                    update_id=2,
                    update_obj={
                        "update_id": 2,
                        "message": {
                            "message_id": 2,
                            "from": {"id": 555111, "is_bot": False, "first_name": "Owner"},
                            "chat": {"id": 555111, "type": "private"},
                            "text": f"/bind {st_rev_mid['pair_code']}",
                        },
                    },
                )
                self.assertEqual(out_dm_second["chat_id"], "-100333444")
                self.assertEqual(out_dm_second["owner_user_id"], "555111")

                # 4) When publish destination is a channel (-100555777), ask_operator ALSO delivers a
                # direct replyable question card to owner DM (555111) BEFORE sending channel card!
                opened_q = c.start_project_review(
                    pid,
                    expected_state_version=secret_proj["state_version"],
                    done_items=["Step 1"],
                    remaining_items=["Step 2"],
                    action="ask_operator",
                    summary_primary="Подтвердить схему каналов?",
                    summary_next="Ответьте 1 или 2.",
                    options=["Оставить канал + ЛС", "Только ЛС"],
                )
                q_rid = opened_q["room"]["room_id"]
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                chan_q_sends = [
                    call
                    for call in mock_api.calls
                    if call["method"] == "sendMessage"
                    and call["fields"].get("chat_id") == "-100555777"
                    and "Подтвердить схему каналов?" in call["fields"].get("text", "")
                ]
                dm_q_sends = [
                    call
                    for call in mock_api.calls
                    if call["method"] == "sendMessage"
                    and call["fields"].get("chat_id") == "555111"
                    and "Подтвердить схему каналов?" in call["fields"].get("text", "")
                ]
                self.assertEqual(len(chan_q_sends), 1)
                self.assertEqual(len(dm_q_sends), 1)
                self.assertNotIn("reply_markup", chan_q_sends[0]["fields"])
                self.assertTrue(json.loads(dm_q_sends[0]["fields"]["reply_markup"])["inline_keyboard"])

                chan_active_mid = int(
                    harness.store.get_or_init_telegram_bot_state("777001")["active_message_id"]
                )
                dm_q_mid = chan_active_mid - 1  # DM card is confirmed BEFORE channel board is posted
                mock_api.push_updates(
                    [
                        {
                            "update_id": 15,
                            "channel_post": {
                                "message_id": 88,
                                "chat": {"id": -100555777, "type": "channel"},
                                "reply_to_message": {"message_id": chan_active_mid},
                                "text": "1",
                            },
                        },
                        {
                            "update_id": 16,
                            "message": {
                                "message_id": 89,
                                "from": {"id": 555111, "is_bot": False, "first_name": "Owner"},
                                "chat": {"id": 555111, "type": "private"},
                                "reply_to_message": {"message_id": dm_q_mid},
                                "text": "1",
                            },
                        },
                    ]
                )
                self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 2)
                q_msgs = c.get_room(q_rid)["operator_messages"]
                self.assertEqual(len(q_msgs), 1)
                self.assertIn("Оставить канал + ЛС", q_msgs[0]["text"])
                worker.run_outbound_step(ignore_debounce=True)
                dm_edits = [
                    call["fields"] for call in mock_api.calls
                    if call["method"] == "editMessageText"
                    and call["fields"].get("chat_id") == "555111"
                    and call["fields"].get("message_id") == str(dm_q_mid)
                ]
                self.assertEqual(json.loads(dm_edits[-1]["reply_markup"])["inline_keyboard"], [])
                self.assertIn("Выбран вариант 1", dm_edits[-1]["text"])

                # 5) Web UI POST /api/telegram/bind can switch destination chat and persists across store reopen.
                bind_body = json.dumps({"chat_id": "-100777888", "owner_user_id": "555111"}).encode("utf-8")
                resp_bind = harness.app.dispatch(
                    "POST",
                    "/api/telegram/bind",
                    {
                        "Host": "127.0.0.1:8765",
                        "Origin": "http://127.0.0.1:8765",
                        "Content-Type": "application/json",
                    },
                    bind_body,
                )
                self.assertEqual(resp_bind.status, 200)
                reopened = harness.store.__class__(tmp / "tg_disc.db")
                st_persisted = reopened.get_or_init_telegram_bot_state("777001")
                self.assertEqual(st_persisted["chat_id"], "-100777888")
                self.assertEqual(st_persisted["owner_user_id"], "555111")
                self.assertTrue(st_persisted["chat_locked"])
            finally:
                mock_api.close()
                harness.close()

    def test_board_groups_stalled_and_idle_projects_below_operator_questions(self) -> None:
        board, _ = render_live_board_section_html(
            projects=[
                {
                    "project_id": "maps",
                    "title": "Карты — обновление маршрутов",
                    "activity_state": "listening_idle",
                    "ball_holder": "operator",
                    "developer_client": "Antigravity",
                },
                {
                    "project_id": "news",
                    "title": "Новости · проверка ленты",
                    "activity_state": "stalled",
                    "developer_client": "Codex",
                    "last_activity_at": 10_000 - 51 * 60,
                    "subtask": "Служебное описание этапа",
                },
            ],
            rooms=[
                {
                    "room_id": "layout",
                    "title": "Макет",
                    "activity_state": "waiting_operator",
                    "ball": "operator_rev",
                    "reviewer_client": "Codex",
                },
            ],
            base_url="",
            now_ts=10_000,
            max_budget_chars=2000,
        )
        self.assertEqual(board.count("<blockquote>"), 3)
        self.assertRegex(board, r"(?s)Нужен ответ.*Макет.*Без движения.*Новости.*Ждут события.*Карты")
        self.assertRegex(board, r"Новости.*Codex.*51 мин")
        self.assertRegex(board, r"Карты.*Antigravity")
        self.assertNotRegex(board, r"проверка ленты|обновление маршрутов|Служебное|Пульс|SSE|listen|🟢|━")

    def test_board_budget_counts_omitted_rows_across_groups_in_utf16(self) -> None:
        projects = [
            {"project_id": str(i), "title": f"Пример {i} 🌍 <тест>", "activity_state": "stalled"}
            for i in range(10)
        ]
        projects.append({"project_id": "later", "title": "Позже", "activity_state": "paused"})
        board, _ = render_live_board_section_html(
            projects=projects, rooms=[], base_url="", now_ts=10_000, max_budget_chars=220,
        )
        shown = board.count("🌍 &lt;тест&gt;")
        self.assertGreater(shown, 0)
        self.assertNotIn("Позже", board)
        self.assertIn(f"Ещё в веб-панели · {len(projects) - shown}", board)
        self.assertLessEqual(_telegram_visible_len(board), 220)

    def test_idle_board_clock_alone_does_not_trigger_an_edit(self) -> None:
        project = {"project_id": "idle", "title": "Ожидание", "activity_state": "listening_idle"}
        first, first_hash = render_live_board_section_html(
            projects=[project], rooms=[], base_url="", now_ts=10_000, max_budget_chars=550,
        )
        later, later_hash = render_live_board_section_html(
            projects=[project], rooms=[], base_url="", now_ts=10_060, max_budget_chars=550,
        )
        self.assertNotEqual(first, later)
        self.assertEqual(first_hash, later_hash)

    def test_short_titles_remain_distinct_without_a_public_url(self) -> None:
        board, _ = render_live_board_section_html(
            projects=[
                {"project_id": "news", "title": "Лента · новости", "activity_state": "stalled"},
                {"project_id": "posts", "title": "Лента · статьи", "activity_state": "stalled"},
            ],
            rooms=[],
            base_url="",
            now_ts=10_000,
            max_budget_chars=2000,
        )
        self.assertRegex(board, r"Лента.*/p/news")
        self.assertRegex(board, r"Лента.*/p/posts")

    def test_old_status_without_an_event_points_to_the_current_board(self) -> None:
        legacy_header = "📡 <b>Живое табло Cross-Review</b>"
        self.assertIn("Актуальная сводка ниже", compose_finalized_old_message_html(legacy_header))

    def test_completed_project_keeps_result_and_path_when_board_moves(self) -> None:
        header, _, _ = render_alert_header_html(
            alert_kind="project_completed",
            project={
                "project_id": "docs",
                "title": "Справка — обновление раздела",
                "completion_summary": "Опубликован раздел <FAQ>.",
                "approved_by_reviewer": False,
            },
            base_url="",
            now_ts=10_000,
        )
        self.assertIn("Справка", header)
        self.assertNotIn("обновление раздела", header)
        self.assertIn("/p/docs", header)
        self.assertIn("закрыто автором", header.lower())
        self.assertIn("Опубликован раздел &lt;FAQ&gt;.", header)
        self.assertEqual(compose_finalized_old_message_html(header), header)

    def test_telegram_worker_edits_live_board_recovers_deleted_message_and_preserves_new_board_on_finalization_failure(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            now = [80_000.0]
            mock_api = _MockTelegramBotBackend(tmp)
            harness = SwappableServerHarness(tmp / "tg_board.db", clock=lambda: now[0])
            harness.store.stall_threshold_sec = 60.0
            try:
                tg_bin = mock_api.cli_bin
                conf_file = tmp / "telegram.conf"
                conf_file.write_text(
                    f'TELEGRAM_TOKEN="777002:SYNTHETIC_BOT_TOKEN_DEF"\n'
                    f'TELEGRAM_CHAT="-100123456"\n'
                    f'{mock_api.extra_conf_lines()}',
                    encoding="utf-8",
                )
                c = harness.client()
                p1 = c.create_project(
                    title="Live Board Recovery",
                    goal="Keep single live board updated.",
                    developer_client="Antigravity",
                    remaining_items=["Task A"],
                )
                pid = p1["project_id"]

                worker = TelegramStatusWorker(
                    harness.store,
                    config_path=conf_file,
                    telegram_bin=tg_bin,
                    base_url_provider=lambda: "http://review.example.test:8765",
                    min_edit_interval_sec=0.0,
                    poll_timeout_sec=0,
                )
                # Initial status board send -> message_id 101.
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                st = harness.store.get_or_init_telegram_bot_state("777002")
                first_mid = st["active_message_id"]
                self.assertEqual(first_mid, 101)

                # Progress update edits message 101 in-place (no new sendMessage).
                now[0] = 80_010.0
                c.update_project_progress(
                    pid,
                    actor="author",
                    expected_state_version=p1["state_version"],
                    current_stage="Writing SQLite migrations",
                )
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                edits_101 = [
                    call
                    for call in mock_api.calls
                    if call["method"] == "editMessageText"
                    and call["fields"].get("message_id") == "101"
                ]
                self.assertEqual(len(edits_101), 1)
                self.assertIn("Writing SQLite migrations", edits_101[0]["fields"]["text"])

                # Simulate `400 message is not modified` on forced edit -> succeeds cleanly without losing 101.
                mock_api.set_fail_edit(101, 400, "Bad Request: message is not modified")
                now[0] = 80_020.0
                c.update_project_progress(
                    pid,
                    actor="author",
                    expected_state_version=2,
                    current_stage="Running unit tests",
                )
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                mock_api.clear_fail_edit(101)
                self.assertEqual(
                    harness.store.get_or_init_telegram_bot_state("777002")["active_message_id"],
                    101,
                )

                # Simulate finalization failure on old message 101 when a new alert (stalled episode) sends 102:
                # new active_message_id=102 MUST be preserved, and stall episode alerts only ONCE!
                mock_api.set_fail_edit(101, 500, "Internal Server Error")
                now[0] = 80_100.0  # >60s since 80_020 -> stalled!
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                st_after_stall = harness.store.get_or_init_telegram_bot_state("777002")
                self.assertEqual(st_after_stall["active_message_id"], 102)
                self.assertEqual(st_after_stall["pending_finalize_message_id"], 101)

                # Next outbound step heals pending_finalize_message_id=101 AND does not send a second stall alert!
                mock_api.clear_fail_edit(101)
                sends_before_heal = len([x for x in mock_api.calls if x["method"] == "sendMessage"])
                worker.run_outbound_step(ignore_debounce=True)
                sends_after_heal = len([x for x in mock_api.calls if x["method"] == "sendMessage"])
                self.assertEqual(sends_after_heal, sends_before_heal)
                st_healed = harness.store.get_or_init_telegram_bot_state("777002")
                self.assertEqual(st_healed["active_message_id"], 102)
                self.assertIsNone(st_healed["pending_finalize_message_id"])

                # Simulate user deleting active message 102 in Telegram (`message to edit not found`):
                # worker clears lost 102 and recreates fresh board 103 on next pass.
                mock_api.set_fail_edit(102, 400, "Bad Request: message to edit not found")
                now[0] = 80_110.0
                c.update_project_progress(
                    pid,
                    actor="author",
                    expected_state_version=3,
                    current_stage="Recovered from stall",
                )
                self.assertFalse(worker.run_outbound_step(ignore_debounce=True))
                self.assertIsNone(
                    harness.store.get_or_init_telegram_bot_state("777002")["active_message_id"]
                )
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                self.assertEqual(
                    harness.store.get_or_init_telegram_bot_state("777002")["active_message_id"],
                    103,
                )

                # Also verify 25-project overflow + long expandable question stays strictly <= 4096 chars!
                many_projects = [
                    {
                        "project_id": f"proj-{idx:02d}",
                        "title": f"Большой проект автоматической синхронизации №{idx}",
                        "status": "active",
                        "phase": "developing",
                        "activity_state": "working" if idx % 2 == 0 else "waiting_pickup",
                        "ball_holder": "author" if idx % 2 == 0 else "reviewer",
                        "developer_client": "Antigravity",
                        "reviewer_client": "Codex",
                        "subtask": "Проверяю граничные случаи сериализации и отказоустойчивости",
                        "last_activity_at": now[0] - idx * 30,
                        "updated_at": now[0] - idx * 30,
                    }
                    for idx in range(25)
                ]
                big_header, _, _ = render_alert_header_html(
                    alert_kind="ask_operator",
                    base_url="http://review.example.test:8765",
                    now_ts=now[0],
                    project=many_projects[0],
                    room={
                        "room_id": "rm-big",
                        "project_id": "proj-00",
                        "ball": "operator_dev",
                        "turn_count": 4,
                        "developer_client": "Antigravity",
                    },
                    turn={
                        "seq": 4,
                        "client_name": "Antigravity",
                        "summary_primary": "Какой лимит очереди выставить для фоновой синхронизации?",
                        "options": [f"Вариант {k}: буфер {k * 100} сообщений" for k in range(1, 7)],
                        "recommendation": "Вариант 2 — оптимален по памяти.",
                        "details": "Подробный технический контекст. " * 80,
                    },
                )
                composed_big, _ = compose_full_telegram_html(
                    header_html=big_header,
                    projects=many_projects,
                    rooms=[],
                    base_url="http://review.example.test:8765",
                    now_ts=now[0],
                )
                self.assertIn("<blockquote expandable>", composed_big)
                self.assertLessEqual(_telegram_visible_len(composed_big), MAX_TELEGRAM_HTML_CHARS)
                self.assertLessEqual(_telegram_visible_len(composed_big), 4096)
            finally:
                mock_api.close()
                harness.close()

    def test_telegram_inbound_swipe_replies_validate_question_binding_expand_options_wake_both_roles_and_survive_mid_batch_crash(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            mock_api = _MockTelegramBotBackend(tmp)
            harness = SwappableServerHarness(tmp / "tg_reply.db")
            try:
                tg_bin = mock_api.cli_bin
                conf_file = tmp / "telegram.conf"
                conf_file.write_text(
                    f'TELEGRAM_TOKEN="777003:SYNTHETIC_BOT_TOKEN_GHI"\n'
                    f'TELEGRAM_CHAT="555222"\n'
                    f'{mock_api.extra_conf_lines()}',
                    encoding="utf-8",
                )
                c = harness.client()
                proj = c.create_project(
                    title="Swipe Reply Project",
                    goal="Answer both author and reviewer questions from phone.",
                    developer_client="Antigravity",
                    remaining_items=["Step 1"],
                    initial_turn={
                        "action": "ask_operator",
                        "summary_primary": "Какой порт использовать для метрик?",
                        "summary_next": "Выберите вариант.",
                        "options": ["9090 (стандартный)", "9100 (отдельный сокет)"],
                        "recommendation": "Вариант 2 — не конфликтует с локальным Prometheus.",
                    },
                )
                pid = proj["project_id"]
                rid = proj["active_room"]["room_id"]
                c.join_project(pid, client_name="Codex", role="reviewer", claim=False)

                worker = TelegramStatusWorker(
                    harness.store,
                    config_path=conf_file,
                    telegram_bin=tg_bin,
                    base_url_provider=lambda: "http://review.example.test:8765",
                    min_edit_interval_sec=0.0,
                    poll_timeout_sec=0,
                )
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                st = harness.store.get_or_init_telegram_bot_state("777003")
                author_q_mid = int(st["active_message_id"])
                sent_html = [
                    x["fields"]["text"]
                    for x in mock_api.calls
                    if x["method"] == "sendMessage"
                ][-1]
                self.assertNotIn("1) 9090 (стандартный)", sent_html)
                self.assertIn("Нажми", sent_html)
                self.assertIn("своим текстом", sent_html)

                # Start author SSE listener waiting for Telegram answer.
                author_woke: dict[str, Any] = {}

                def _listen_author() -> None:
                    author_woke["out"] = c.listen_for_project(
                        pid,
                        role="author",
                        watched_room_id=rid,
                        overall_timeout_sec=4.0,
                    )

                th_a = threading.Thread(target=_listen_author, daemon=True)
                th_a.start()
                time.sleep(0.08)

                # Test invalid inputs first: unauthorized chat, unswiped text, and out-of-range option "9".
                mock_api.push_updates(
                    [
                        {
                            "update_id": 500,
                            "message": {
                                "message_id": 10,
                                "from": {"id": 999000, "is_bot": False},
                                "chat": {"id": 999000, "type": "private"},
                                "reply_to_message": {"message_id": author_q_mid},
                                "text": "2",
                            },
                        },
                        {
                            "update_id": 501,
                            "message": {
                                "message_id": 11,
                                "from": {"id": 555222, "is_bot": False},
                                "chat": {"id": 555222, "type": "private"},
                                "text": "2",
                            },
                        },
                        {
                            "update_id": 502,
                            "message": {
                                "message_id": 12,
                                "from": {"id": 555222, "is_bot": False},
                                "chat": {"id": 555222, "type": "private"},
                                "reply_to_message": {"message_id": author_q_mid},
                                "text": "9",
                            },
                        },
                    ]
                )
                self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 3)
                self.assertEqual(len(c.get_room(rid)["operator_messages"]), 0)
                self.assertTrue(th_a.is_alive())

                # Simulate crash mid-batch after processing update_id=503 (valid answer "2") before update_id=504:
                mock_api.push_updates(
                    [
                        {
                            "update_id": 503,
                            "message": {
                                "message_id": 13,
                                "from": {"id": 555222, "is_bot": False},
                                "chat": {"id": 555222, "type": "private"},
                                "reply_to_message": {"message_id": author_q_mid},
                                "text": "2",
                            },
                        },
                        {
                            "update_id": 504,
                            "message": {
                                "message_id": 14,
                                "from": {"id": 555222, "is_bot": False},
                                "chat": {"id": 555222, "type": "private"},
                                "text": "/status",
                            },
                        },
                    ]
                )
                orig_proc = harness.store.process_telegram_inbound_update
                calls_seen = 0

                def _crash_on_second(*args: Any, **kwargs: Any) -> dict[str, Any]:
                    nonlocal calls_seen
                    calls_seen += 1
                    if calls_seen == 2:
                        raise RuntimeError("simulated mid-batch worker crash")
                    return orig_proc(*args, **kwargs)

                with patch.object(
                    harness.store,
                    "process_telegram_inbound_update",
                    side_effect=_crash_on_second,
                ):
                    with self.assertRaises(RuntimeError):
                        worker.run_inbound_step(poll_timeout_override=0)

                # Update 503 ALREADY committed its offset (next_update_id == 504) and woke author!
                th_a.join(timeout=3.0)
                self.assertFalse(th_a.is_alive())
                self.assertTrue(author_woke["out"]["room"]["operator_answered"])
                st_mid = harness.store.get_or_init_telegram_bot_state("777003")
                self.assertEqual(st_mid["next_update_id"], 504)
                msgs_after_503 = c.get_room(rid)["operator_messages"]
                self.assertEqual(len(msgs_after_503), 1)
                self.assertEqual(msgs_after_503[0]["target_role"], "author")
                self.assertIn("Выбран вариант 2: 9100 (отдельный сокет)", msgs_after_503[0]["text"])

                self.assertTrue(any(
                    f"✅ Выбран вариант 2 · /p/{pid} · ход №1" in call["fields"].get("text", "")
                    for call in mock_api.calls if call["method"] == "sendMessage"
                ))

                # Restarting inbound step picks up from 504 without re-running 503!
                self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 1)
                self.assertEqual(
                    harness.store.get_or_init_telegram_bot_state("777003")["next_update_id"],
                    505,
                )
                self.assertEqual(len(c.get_room(rid)["operator_messages"]), 1)

                # Author advances turn -> stale late reply to `author_q_mid` MUST be rejected!
                c.send_turn(
                    rid,
                    actor="author",
                    expected_turn_seq=1,
                    seen_operator_msg_id=msgs_after_503[0]["id"],
                    action="review",
                    summary_primary="Configured port 9100.",
                    summary_next="Reviewer checks metrics endpoint.",
                )
                mock_api.push_updates(
                    [
                        {
                            "update_id": 505,
                            "message": {
                                "message_id": 15,
                                "from": {"id": 555222, "is_bot": False},
                                "chat": {"id": 555222, "type": "private"},
                                "reply_to_message": {"message_id": author_q_mid},
                                "text": "1",
                            },
                        }
                    ]
                )
                self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 1)
                self.assertEqual(len(c.get_room(rid)["operator_messages"]), 1)

                # Now Reviewer asks a question (`operator_rev`), worker posts reviewer question card,
                # and swipe-reply wakes Reviewer too!
                c.send_turn(
                    rid,
                    actor="reviewer",
                    expected_turn_seq=2,
                    seen_operator_msg_id=msgs_after_503[0]["id"],
                    action="ask_operator",
                    summary_primary="Открывать ли метрики на внешнем интерфейсе?",
                    summary_next="Ответьте текстом.",
                )
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                rev_q_mid = int(
                    harness.store.get_or_init_telegram_bot_state("777003")["active_message_id"]
                )
                self.assertNotEqual(rev_q_mid, author_q_mid)

                rev_woke: dict[str, Any] = {}

                def _listen_rev() -> None:
                    rev_woke["out"] = c.listen_for_project(
                        pid,
                        role="reviewer",
                        overall_timeout_sec=4.0,
                    )

                th_r = threading.Thread(target=_listen_rev, daemon=True)
                th_r.start()
                time.sleep(0.08)

                mock_api.push_updates(
                    [
                        {
                            "update_id": 506,
                            "message": {
                                "message_id": 16,
                                "from": {"id": 555222, "is_bot": False},
                                "chat": {"id": 555222, "type": "private"},
                                "reply_to_message": {"message_id": rev_q_mid},
                                "text": "Нет, слушаем только на 127.0.0.1.",
                            },
                        }
                    ]
                )
                self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 1)
                th_r.join(timeout=3.0)
                self.assertFalse(th_r.is_alive())
                self.assertTrue(rev_woke["out"]["room"]["operator_answered"])
                msgs_final = c.get_room(rid)["operator_messages"]
                self.assertEqual(len(msgs_final), 2)
                self.assertEqual(msgs_final[-1]["target_role"], "reviewer")
                self.assertEqual(msgs_final[-1]["text"], "Нет, слушаем только на 127.0.0.1.")

                # Also verify group chat decision authority: non-owner member in the bound group is rejected!
                conf_file.write_text(
                    f'TELEGRAM_TOKEN="777003:SYNTHETIC_BOT_TOKEN_GHI"\n'
                    f'TELEGRAM_CHAT="-100444555"\n'
                    f'TELEGRAM_OWNER_ID="555222"\n'
                    f'{mock_api.extra_conf_lines()}',
                    encoding="utf-8",
                )
                grp_room = c.create_room(
                    title="Group Owner Check",
                    developer_client="Antigravity",
                    initial_turn={
                        "action": "ask_operator",
                        "summary_primary": "Включить строгий режим?",
                        "summary_next": "1 или 2",
                        "options": ["Да", "Нет"],
                    },
                )
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                grp_q_mid = int(
                    harness.store.get_or_init_telegram_bot_state("777003")["active_message_id"]
                )
                group_questions = [
                    call["fields"] for call in mock_api.calls
                    if call["method"] == "sendMessage" and call["fields"]["chat_id"] == "-100444555"
                    and "Включить строгий режим?" in call["fields"]["text"]
                ]
                self.assertEqual(len(group_questions), 1)
                self.assertNotIn("reply_markup", group_questions[0])
                mock_api.push_updates(
                    [
                        {
                            "update_id": 507,
                            "message": {
                                "message_id": 17,
                                "from": {"id": 888111, "is_bot": False, "first_name": "Coworker"},
                                "chat": {"id": -100444555, "type": "supergroup"},
                                "reply_to_message": {"message_id": grp_q_mid},
                                "text": "2",
                            },
                        },
                        {
                            "update_id": 508,
                            "message": {
                                "message_id": 18,
                                "from": {"id": 555222, "is_bot": False, "first_name": "Owner"},
                                "chat": {"id": -100444555, "type": "supergroup"},
                                "reply_to_message": {"message_id": grp_q_mid},
                                "text": "1",
                            },
                        },
                    ]
                )
                self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 2)
                grp_msgs = c.get_room(grp_room["room_id"])["operator_messages"]
                self.assertEqual(len(grp_msgs), 1)
                self.assertIn("Выбран вариант 1: Да", grp_msgs[0]["text"])
            finally:
                mock_api.close()
                harness.close()

    def test_webhook_coexistence_zero_telegram_activity_when_unconfigured_and_auto_deploy_telegram_cli_sync(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            webhook_Deliveries: list[dict[str, Any]] = []
            wh_ev = threading.Event()

            def _fake_wh_sender(
                url: str,
                headers: dict[str, str],
                body: bytes,
                timeout: float,
            ) -> tuple[int, str]:
                webhook_Deliveries.append(json.loads(body.decode("utf-8")))
                wh_ev.set()
                return 200, "ok"

            # 1) Server without Telegram configured continues delivering webhooks with zero Telegram threads.
            harness = SwappableServerHarness(
                tmp / "coexist.db",
                notify_webhook_url="http://webhook.example.test/hook",
                webhook_sender=_fake_wh_sender,
            )
            try:
                tg_threads = [
                    t.name for t in threading.enumerate() if "xreview-telegram" in t.name
                ]
                self.assertEqual(tg_threads, [])
                c = harness.client()
                c.create_room(
                    title="Webhook Coexistence",
                    developer_client="Antigravity",
                    initial_turn={
                        "action": "ask_operator",
                        "summary_primary": "Check webhook firing",
                        "summary_next": "Reply",
                    },
                )
                self.assertTrue(wh_ev.wait(timeout=2.0))
                self.assertEqual(webhook_Deliveries[0]["notification_type"], "ask_operator")
            finally:
                harness.close()

            # 2) `ensure_telegram_cli_installed` + `run_deploy_cycle(..., sync_telegram_cli=True)`
            # installs/updates `telegram` executable from a bare Git repo and normalizes `telegram.conf` to 0640.
            tg_src = tmp / "tg-src"
            tg_src.mkdir()
            run_git(tg_src, "init", "-b", "master")
            run_git(tg_src, "config", "user.name", "Tester")
            run_git(tg_src, "config", "user.email", "tester@example.test")
            tg_sha1 = commit_files(
                tg_src,
                {"telegram": '#!/usr/bin/env bash\necho "telegram-cli-v1"\n'},
                "Initial telegram.sh",
            )
            tg_bare = tmp / "tg-upstream.git"
            run_git(tmp, "clone", "--bare", str(tg_src), str(tg_bare))

            app_root = tmp / "app-root"
            target_bin = tmp / "bin" / "telegram"
            conf_path = tmp / "telegram.conf"
            conf_path.write_text('TELEGRAM_TOKEN="123456:SYNTHETIC_TOK"\n', encoding="utf-8")
            conf_path.chmod(0o600)

            ensure_telegram_config_permissions(conf_path)
            self.assertEqual(stat.S_IMODE(conf_path.stat().st_mode), 0o640)

            installed_sha = ensure_telegram_cli_installed(
                app_root,
                clone_url=str(tg_bare),
                branch="master",
                expected_sha=tg_sha1,
                target_bin=target_bin,
            )
            self.assertEqual(installed_sha, tg_sha1)
            self.assertTrue(os.access(target_bin, os.X_OK))
            out_v1 = subprocess.check_output([str(target_bin)], text=True).strip()
            self.assertEqual(out_v1, "telegram-cli-v1")

            # Advance telegram.sh upstream to v2 (plus a broken-syntax commit v3):
            # - while pinned to `tg_sha1`, `target_bin` stays on v1 without even pulling v2/v3!
            # - attempting to install broken-syntax `tg_sha_bad` raises DeployError and leaves v1 intact!
            # - updating pin to `tg_sha2` atomically updates `target_bin` to v2 even when cross-review is up_to_date!
            tg_sha2 = commit_files(
                tg_src,
                {"telegram": '#!/usr/bin/env bash\necho "telegram-cli-v2"\n'},
                "Update telegram.sh v2",
            )
            tg_sha_bad = commit_files(
                tg_src,
                {"telegram": '#!/usr/bin/env bash\nif [[ broken syntax\n'},
                "Broken syntax v3",
            )
            run_git(tg_src, "push", str(tg_bare), "master:master")

            fake_xr_sha = "a" * 40
            (app_root / "releases" / fake_xr_sha).mkdir(parents=True)
            (app_root / "releases" / fake_xr_sha / "BUILD_COMMIT").write_text(
                fake_xr_sha + "\n", encoding="utf-8"
            )
            (app_root / "current").symlink_to(app_root / "releases" / fake_xr_sha)

            res_still_v1 = run_deploy_cycle(
                app_root=app_root,
                github_repo="example/cross-review",
                clone_url="https://example.test/cross-review.git",
                ref_resolver=lambda url, br: tg_sha_bad if url == str(tg_bare) else fake_xr_sha,
                health_fetcher=lambda _u: fake_xr_sha,
                sync_telegram_cli=True,
                telegram_cli_clone_url=str(tg_bare),
                telegram_cli_branch="master",
                telegram_cli_expected_sha=tg_sha1,
                telegram_cli_bin=target_bin,
                telegram_conf_path=conf_path,
            )
            self.assertEqual(res_still_v1.outcome, "up_to_date")
            self.assertEqual(
                subprocess.check_output([str(target_bin)], text=True).strip(),
                "telegram-cli-v1",
            )

            # Broken syntax commit fails validation and preserves working v1 binary!
            res_bad_pin = run_deploy_cycle(
                app_root=app_root,
                github_repo="example/cross-review",
                clone_url="https://example.test/cross-review.git",
                ref_resolver=lambda _url, _br: fake_xr_sha,
                health_fetcher=lambda _u: fake_xr_sha,
                sync_telegram_cli=True,
                telegram_cli_clone_url=str(tg_bare),
                telegram_cli_branch="master",
                telegram_cli_expected_sha=tg_sha_bad,
                telegram_cli_bin=target_bin,
                telegram_conf_path=conf_path,
            )
            self.assertEqual(res_bad_pin.outcome, "up_to_date")
            self.assertEqual(
                subprocess.check_output([str(target_bin)], text=True).strip(),
                "telegram-cli-v1",
            )

            res = run_deploy_cycle(
                app_root=app_root,
                github_repo="example/cross-review",
                clone_url="https://example.test/cross-review.git",
                ref_resolver=lambda url, br: tg_sha2 if url == str(tg_bare) else fake_xr_sha,
                health_fetcher=lambda _u: fake_xr_sha,
                sync_telegram_cli=True,
                telegram_cli_clone_url=str(tg_bare),
                telegram_cli_branch="master",
                telegram_cli_expected_sha=tg_sha2,
                telegram_cli_bin=target_bin,
                telegram_conf_path=conf_path,
            )
            self.assertEqual(res.outcome, "up_to_date")
            out_v2 = subprocess.check_output([str(target_bin)], text=True).strip()
            self.assertEqual(out_v2, "telegram-cli-v2")

            # Pointing `target_bin` (`XREVIEW_TELEGRAM_BIN`) at a different pre-existing executable
            # MUST detect the content SHA-256 mismatch against `.telegram-cli-sha` and overwrite it with `tg_sha2`!
            relocated_bin = tmp / "bin" / "telegram-relocated"
            relocated_bin.write_text('#!/usr/bin/env bash\necho "stale-other-file"\n', encoding="utf-8")
            relocated_bin.chmod(0o755)
            ensure_telegram_cli_installed(
                app_root,
                clone_url=str(tg_bare),
                branch="master",
                expected_sha=tg_sha2,
                target_bin=relocated_bin,
            )
            self.assertEqual(
                subprocess.check_output([str(relocated_bin)], text=True).strip(),
                "telegram-cli-v2",
            )

    def test_trusted_base_url_ignores_forged_host_headers_and_repo_has_no_private_ips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            mock_api = _MockTelegramBotBackend(tmp)
            harness = SwappableServerHarness(tmp / "trusted_links.db")
            try:
                conf_file = tmp / "telegram.conf"
                conf_file.write_text(
                    f'TELEGRAM_TOKEN="777010:SYNTHETIC_TOK_TRUST"\n'
                    f'TELEGRAM_CHAT="555333"\n'
                    f'{mock_api.extra_conf_lines()}',
                    encoding="utf-8",
                )
                c = harness.client()
                c.create_project(
                    title="Trusted Link Check",
                    goal="Never render forged Host header in Telegram board.",
                    developer_client="Antigravity",
                    remaining_items=["Step 1"],
                )
                # Send unauthenticated HTTP requests with forged Host headers.
                harness.app.dispatch("GET", "/api/health", {"Host": "phishing.attacker.example:8765"})
                harness.app.dispatch("GET", "/api/rooms", {"Host": "second.attacker.example"})
                self.assertFalse(hasattr(harness.app, "observed_base_url"))

                self.assertEqual(resolve_trusted_base_url("", "0.0.0.0", 8765), "")
                self.assertEqual(resolve_trusted_base_url("", "127.0.0.1", 8765), "")
                self.assertEqual(
                    resolve_trusted_base_url("https://reviews.example.test/", "0.0.0.0", 8765),
                    "https://reviews.example.test",
                )
                self.assertEqual(
                    resolve_trusted_base_url("", "review-box.example.test", 8765),
                    "http://review-box.example.test:8765",
                )

                worker = TelegramStatusWorker(
                    harness.store,
                    config_path=conf_file,
                    telegram_bin=mock_api.cli_bin,
                    base_url_provider=lambda: resolve_trusted_base_url(
                        harness.store.public_base_url, "0.0.0.0", 8765
                    ),
                    min_edit_interval_sec=0.0,
                    poll_timeout_sec=0,
                )
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                sent_texts = [
                    call["fields"].get("text", "")
                    for call in mock_api.calls
                    if call["method"] == "sendMessage"
                ]
                self.assertEqual(len(sent_texts), 1)
                self.assertNotIn("phishing.attacker.example", sent_texts[0])
                self.assertNotIn("second.attacker.example", sent_texts[0])
            finally:
                mock_api.close()
                harness.close()

            # Verify zero private RFC1918 literals exist anywhere in tracked repo files.
            repo_root = Path(__file__).resolve().parent.parent
            grep_proc = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo_root),
                    "grep",
                    "-E",
                    r"\b(10\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|192\.168\.[0-9]{1,3}\.[0-9]{1,3})\b",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(grep_proc.stdout.strip(), "")

    def test_reply_choice_strict_option_grammar_and_full_280_char_options_without_truncation(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            mock_api = _MockTelegramBotBackend(tmp)
            harness = SwappableServerHarness(tmp / "reply_choice.db")
            try:
                conf_file = tmp / "telegram.conf"
                conf_file.write_text(
                    f'TELEGRAM_TOKEN="777011:SYNTHETIC_TOK_CHOICE"\n'
                    f'TELEGRAM_CHAT="555444"\n'
                    f'{mock_api.extra_conf_lines()}',
                    encoding="utf-8",
                )
                c = harness.client()
                prefix_235 = "Конфигурация кластера репликации с проверкой контрольных сумм и журналированием: " + ("А" * 154)
                self.assertEqual(len(prefix_235), 235)
                opt_a = prefix_235 + " — РЕЖИМ_SYNC_QUORUM_A_240"
                opt_b = prefix_235 + " — РЕЖИМ_ASYNC_STREAM_B_240"
                self.assertGreater(len(opt_a), 255)
                self.assertLessEqual(len(opt_a), 280)

                worker = TelegramStatusWorker(
                    harness.store,
                    config_path=conf_file,
                    telegram_bin=mock_api.cli_bin,
                    base_url_provider=lambda: "http://review.example.test:8765",
                    min_edit_interval_sec=0.0,
                    poll_timeout_sec=0,
                )

                def _ask_and_reply(reply_text: str, upd_id: int) -> tuple[str, str]:
                    rm = c.create_room(
                        title=f"Choice Case {upd_id}",
                        developer_client="Antigravity",
                        initial_turn={
                            "action": "ask_operator",
                            "summary_primary": "Какой режим репликации включаем?",
                            "summary_next": "Ответьте номером или текстом.",
                            "options": [opt_a, opt_b],
                        },
                    )
                    self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                    mid = int(
                        harness.store.get_or_init_telegram_bot_state("777011")["active_message_id"]
                    )
                    html_sent = [
                        call["fields"]["text"]
                        for call in mock_api.calls
                        if call["method"] == "sendMessage"
                    ][-1]
                    mock_api.push_updates(
                        [
                            {
                                "update_id": upd_id,
                                "message": {
                                    "message_id": upd_id,
                                    "from": {"id": 555444, "is_bot": False},
                                    "chat": {"id": 555444, "type": "private"},
                                    "reply_to_message": {"message_id": mid},
                                    "text": reply_text,
                                },
                            }
                        ]
                    )
                    self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 1)
                    recorded = c.get_room(rm["room_id"])["operator_messages"][-1]["text"]
                    return html_sent, recorded

                # Free-text replies starting with a digit MUST stay verbatim free text!
                html1, rec_decimal = _ask_and_reply("2.5 дня на проверку, выпускать рано", 701)
                self.assertIn("РЕЖИМ_SYNC_QUORUM_A_240", html1)
                self.assertIn("РЕЖИМ_ASYNC_STREAM_B_240", html1)
                self.assertEqual(rec_decimal, "2.5 дня на проверку, выпускать рано")

                _, rec_date = _ask_and_reply("2-го января обсудим", 702)
                self.assertEqual(rec_date, "2-го января обсудим")

                _, rec_phrase = _ask_and_reply("2 варианта не подходят, нужен третий", 703)
                self.assertEqual(rec_phrase, "2 варианта не подходят, нужен третий")

                # Explicit option syntax `2) comment\nline 2` expands full 260+ char option B + multiline tail!
                _, rec_opt2 = _ask_and_reply("2) плюс алерт на отставание\nвторая строка", 704)
                self.assertIn(f"Выбран вариант 2: {opt_b}", rec_opt2)
                self.assertIn("плюс алерт на отставание\nвторая строка", rec_opt2)
            finally:
                mock_api.close()
                harness.close()

    def test_outbound_event_pagination_never_skips_completions_and_skips_stale_questions_and_timeouts(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            mock_api = _MockTelegramBotBackend(tmp)
            harness = SwappableServerHarness(tmp / "cursor_pages.db")
            try:
                conf_file = tmp / "telegram.conf"
                conf_file.write_text(
                    f'TELEGRAM_TOKEN="777012:SYNTHETIC_TOK_CURSOR"\n'
                    f'TELEGRAM_CHAT="555555"\n'
                    f'{mock_api.extra_conf_lines()}',
                    encoding="utf-8",
                )
                c = harness.client()
                worker = TelegramStatusWorker(
                    harness.store,
                    config_path=conf_file,
                    telegram_bin=mock_api.cli_bin,
                    base_url_provider=lambda: "http://review.example.test:8765",
                    min_edit_interval_sec=0.0,
                    poll_timeout_sec=0,
                )

                # Create initial project and flush initial status board so cursor starts cleanly.
                proj = c.create_project(
                    title="Burst Completion Project",
                    goal="Deliver completion across >64 events.",
                    developer_client="Antigravity",
                    remaining_items=["Step 1"],
                )
                pid = proj["project_id"]
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))

                # 1) Stale ask_operator + stale pickup_timeout before worker runs MUST be skipped!
                stale_rm = c.create_room(
                    title="Already Resolved Question",
                    developer_client="Antigravity",
                    initial_turn={
                        "action": "ask_operator",
                        "summary_primary": "Устаревший вопрос?",
                        "summary_next": "Уже решён.",
                    },
                )
                c.send_operator_message(stale_rm["room_id"], text="Решено в веб-панели.")
                c.send_turn(
                    stale_rm["room_id"],
                    actor="author",
                    expected_turn_seq=1,
                    seen_operator_msg_id=1,
                    action="review",
                    summary_primary="Двинулись дальше.",
                    summary_next="Ревьюер смотрит код.",
                )

                # 2) Generate >70 project progress events followed by final review approval (`project_completed`)
                # so completion sits on page 2 (>64 events) in a single outbound burst!
                cur_ver = c.get_project(pid)["state_version"]
                for i in range(72):
                    upd = c.update_project_progress(
                        pid,
                        actor="author",
                        expected_state_version=cur_ver,
                        current_stage=f"Шаг пакетной обработки №{i + 1}",
                    )
                    cur_ver = upd["project"]["state_version"]

                opened_final = c.start_project_review(
                    pid,
                    expected_state_version=cur_ver,
                    done_items=["Step 1"],
                    remaining_items=[],
                    final_review=True,
                    summary_primary="Все 72 шага готовы.",
                    summary_next="Финальное одобрение.",
                )
                c.join_project(pid, client_name="Codex", role="reviewer", claim=True)
                c.send_turn(
                    opened_final["room"]["room_id"],
                    actor="reviewer",
                    expected_turn_seq=1,
                    action="done",
                    summary_primary="Проект полностью проверен и закрыт.",
                    summary_next="Готово.",
                )

                sends_before = len([x for x in mock_api.calls if x["method"] == "sendMessage"])
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                new_sends = [x for x in mock_api.calls if x["method"] == "sendMessage"][sends_before:]
                sent_bodies = [x["fields"]["text"] for x in new_sends]
                # Stale ask_operator was NOT posted, while page-2 project_completed WAS posted!
                self.assertFalse(any("Устаревший вопрос?" in body for body in sent_bodies))
                self.assertTrue(any("Burst Completion Project" in body and "заверш" in body.lower() for body in sent_bodies))
            finally:
                mock_api.close()
                harness.close()

    def test_deleted_active_question_restores_replyable_card_multiple_old_boards_finalize_and_html_never_slices_tags(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            now = [90_000.0]
            mock_api = _MockTelegramBotBackend(tmp)
            harness = SwappableServerHarness(tmp / "lost_q_old_boards.db", clock=lambda: now[0])
            try:
                conf_file = tmp / "telegram.conf"
                conf_file.write_text(
                    f'TELEGRAM_TOKEN="777013:SYNTHETIC_TOK_LOSTQ"\n'
                    f'TELEGRAM_CHAT="555666"\n'
                    f'{mock_api.extra_conf_lines()}',
                    encoding="utf-8",
                )
                c = harness.client()
                worker = TelegramStatusWorker(
                    harness.store,
                    config_path=conf_file,
                    telegram_bin=mock_api.cli_bin,
                    base_url_provider=lambda: "http://review.example.test:8765",
                    min_edit_interval_sec=0.0,
                    poll_timeout_sec=0,
                )

                # Ask #1 -> mid 101; simulate 500 on editing 101 when Ask #2 arrives -> mid 102;
                # simulate 500 on editing 102 when Ask #3 arrives -> mid 103!
                r1 = c.create_room(
                    title="Question Room 1",
                    developer_client="Antigravity",
                    initial_turn={"action": "ask_operator", "summary_primary": "Q1?", "summary_next": "Reply"},
                )
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                mid1 = int(harness.store.get_or_init_telegram_bot_state("777013")["active_message_id"])
                mock_api.set_fail_edit(mid1, 500, "Internal Server Error")

                r2 = c.create_room(
                    title="Question Room 2",
                    developer_client="Antigravity",
                    initial_turn={"action": "ask_operator", "summary_primary": "Q2?", "summary_next": "Reply"},
                )
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                mid2 = int(harness.store.get_or_init_telegram_bot_state("777013")["active_message_id"])
                self.assertNotEqual(mid2, mid1)
                mock_api.set_fail_edit(mid2, 500, "Internal Server Error")

                r3 = c.create_room(
                    title="Question Room 3",
                    developer_client="Antigravity",
                    initial_turn={
                        "action": "ask_operator",
                        "summary_primary": "Q3 active?",
                        "summary_next": "Reply 1 or 2",
                        "options": ["Option Alpha", "Option Beta"],
                    },
                )
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                mid3 = int(harness.store.get_or_init_telegram_bot_state("777013")["active_message_id"])
                self.assertEqual(len(harness.store.list_telegram_unfinalized_targets("777013", "555666")), 2)

                # Clear 500 on mid1 & mid2 -> next step finalizes BOTH old boards!
                mock_api.clear_fail_edit(mid1)
                mock_api.clear_fail_edit(mid2)
                worker.run_outbound_step(ignore_debounce=True)
                self.assertEqual(harness.store.list_telegram_unfinalized_targets("777013", "555666"), [])

                # Now simulate user deleting active question mid3 (`message to edit not found`),
                # while r1, r2, and r3 are all still waiting on operator_dev:
                # worker MUST restore ONLY deleted r3 as a replyable `ask_operator` card (mid4),
                # without duplicating surviving r1/r2 cards!
                mock_api.set_fail_edit(mid3, 400, "Bad Request: message to edit not found")
                now[0] += 15.0
                c.create_project(
                    title="Background Progress Trigger",
                    goal="Trigger edit on mid3.",
                    developer_client="Antigravity",
                    remaining_items=["S1"],
                )
                sends_before_restore = len([x for x in mock_api.calls if x["method"] == "sendMessage"])
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                restored_sends = [x for x in mock_api.calls if x["method"] == "sendMessage"][sends_before_restore:]
                self.assertEqual(len(restored_sends), 1)
                self.assertIn("Q3 active?", restored_sends[0]["fields"]["text"])
                mid4 = int(harness.store.get_or_init_telegram_bot_state("777013")["active_message_id"])
                self.assertNotEqual(mid4, mid3)

                # Swipe-replying to restored mid4 answers r3!
                mock_api.push_updates(
                    [
                        {
                            "update_id": 801,
                            "message": {
                                "message_id": 801,
                                "from": {"id": 555666, "is_bot": False},
                                "chat": {"id": 555666, "type": "private"},
                                "reply_to_message": {"message_id": mid4},
                                "text": "2",
                            },
                        }
                    ]
                )
                self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 1)
                self.assertEqual(len(c.get_room(r1["room_id"])["operator_messages"]), 0)
                self.assertEqual(len(c.get_room(r2["room_id"])["operator_messages"]), 0)
                r3_msgs = c.get_room(r3["room_id"])["operator_messages"]
                self.assertEqual(len(r3_msgs), 1)
                self.assertIn("Выбран вариант 2: Option Beta", r3_msgs[0]["text"])

                # The first question still accepts a reply after its board moved twice.
                mock_api.push_updates([{
                    "update_id": 802,
                    "message": {
                        "message_id": 802,
                        "from": {"id": 555666, "is_bot": False},
                        "chat": {"id": 555666, "type": "private"},
                        "reply_to_message": {"message_id": mid1},
                        "text": "Перенести на пятницу",
                    },
                }])
                self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 1)
                self.assertEqual(c.get_room(r1["room_id"])["operator_messages"][0]["text"], "Перенести на пятницу")
                self.assertEqual(c.get_room(r2["room_id"])["operator_messages"], [])
                self.assertEqual(c.get_room(r3["room_id"])["operator_messages"], r3_msgs)

                # Verify HTML safety & full visibility with 8 x 280-char C++ `<vector>`/`<map>` options
                # sharing a 271-char prefix AND with all fields filled with `&`!
                cpp_prefix = ("C++ шаблоны <vector> и <map>. " * 10)[:271]
                self.assertEqual(len(cpp_prefix), 271)
                heavy_opts = [f"{cpp_prefix} Режим №{k}" for k in range(1, 9)]
                self.assertTrue(all(len(o) == 280 for o in heavy_opts))
                heavy_hdr, _, _ = render_alert_header_html(
                    alert_kind="ask_operator",
                    base_url="http://review.example.test:8765",
                    now_ts=now[0],
                    project=None,
                    room={
                        "room_id": "rm-heavy",
                        "title": "&" * 110,
                        "ball": "operator_dev",
                        "turn_count": 9,
                        "developer_client": "&" * 40,
                    },
                    turn={
                        "seq": 9,
                        "client_name": "&" * 40,
                        "summary_primary": "Суть вопроса видна полностью " + ("&" * 210),
                        "options": heavy_opts,
                        "recommendation": "&" * 280,
                        "details": ("Технический контекст с & < > " * 60),
                    },
                )
                live_heavy, _ = compose_full_telegram_html(
                    header_html=heavy_hdr,
                    projects=[],
                    rooms=[],
                    base_url="http://review.example.test:8765",
                    now_ts=now[0],
                )
                final_heavy = compose_finalized_old_message_html(heavy_hdr)
                self.assertEqual(final_heavy, heavy_hdr)
                for sample_html in (live_heavy, final_heavy):
                    self.assertLessEqual(_telegram_visible_len(sample_html), MAX_TELEGRAM_HTML_CHARS)
                    self.assertLessEqual(_telegram_visible_len(sample_html), 4096)
                    self.assertIn("Суть вопроса видна полностью", sample_html)
                    for k in range(1, 9):
                        self.assertIn(f"Режим №{k}", sample_html)
                    self.assertEqual(
                        sample_html.count("<blockquote"),
                        sample_html.count("</blockquote>"),
                    )
                    self.assertEqual(sample_html.count("<b>"), sample_html.count("</b>"))
                    self.assertEqual(sample_html.count("<i>"), sample_html.count("</i>"))
                    self.assertIsNone(re.search(r"&(?!(?:amp|lt|gt|quot|#x27);)", sample_html))
            finally:
                mock_api.close()
                harness.close()

    def test_config_isolation_rate_limit_429_backoff_without_leaking_updates_and_avatar_timeout_killpg(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            # 1) Conflicting TOKEN vs TELEGRAM_TOKEN and CHATS vs TELEGRAM_CHAT are rejected in either order.
            bad_tok = tmp / "bad_tok.conf"
            bad_tok.write_text(
                'TOKEN="111111:AAA_TOKEN_ONE"\nTELEGRAM_TOKEN="222222:BBB_TOKEN_TWO"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                parse_telegram_config_file(bad_tok)

            bad_chat = tmp / "bad_chat.conf"
            bad_chat.write_text(
                'TELEGRAM_TOKEN="111111:AAA_TOKEN_ONE"\nTELEGRAM_CHAT="100"\nCHATS=("200")\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                parse_telegram_config_file(bad_chat)

            bad_space = tmp / "bad_space.conf"
            bad_space.write_text(
                'TELEGRAM_TOKEN= 111111:ACCIDENTAL_SPACE_SECRET_VAL\nTELEGRAM_CHAT="100"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as ctx_sp:
                parse_telegram_config_file(bad_space)
            self.assertNotIn("ACCIDENTAL_SPACE_SECRET_VAL", str(ctx_sp.exception))

            # 2) `_default_cli_runner` strips inherited TOKEN / TELEGRAM_* env vars AND kills hanging child process groups!
            env_probe = tmp / "env_probe.sh"
            child_pid_file = tmp / "hanging_child.pid"
            env_probe.write_text(
                textwrap.dedent(
                    f"""\
                    #!/usr/bin/env bash
                    if [[ "${{1:-}}" == "check-env" ]]; then
                      echo "TOK=${{TOKEN:-}}|TG_TOK=${{TELEGRAM_TOKEN:-}}|TG_CHAT=${{TELEGRAM_CHAT:-}}"
                      exit 0
                    fi
                    sleep 60 &
                    echo $! > {str(child_pid_file)!r}
                    wait
                    """
                ),
                encoding="utf-8",
            )
            env_probe.chmod(0o755)
            with patch.dict(
                os.environ,
                {
                    "TOKEN": "LEAKED_ENV_TOKEN",
                    "TELEGRAM_TOKEN": "LEAKED_TG_TOKEN",
                    "TELEGRAM_CHAT": "999999",
                },
                clear=False,
            ):
                env_res = TelegramStatusWorker._default_cli_runner(
                    [str(env_probe), "check-env"], None, 8.0
                )
            self.assertEqual(env_res.returncode, 0)
            self.assertEqual(env_res.stdout.strip(), "TOK=|TG_TOK=|TG_CHAT=")

            t0 = time.monotonic()
            hang_res = TelegramStatusWorker._default_cli_runner([str(env_probe), "hang"], None, 0.35)
            elapsed = time.monotonic() - t0
            self.assertEqual(hang_res.returncode, 124)
            self.assertLess(elapsed, 2.5)
            self.assertTrue(child_pid_file.is_file())
            spawned_child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
            time.sleep(0.05)
            with self.assertRaises(ProcessLookupError):
                os.kill(spawned_child_pid, 0)

            # 3) Avatar `-A` timeout does NOT block outbound status board delivery and sets 300s avatar retry cooldown;
            #    HTTP 429 `retry_after` backs off both inbound and outbound without leaking private message text in logs!
            mock_api = _MockTelegramBotBackend(tmp)
            harness = SwappableServerHarness(tmp / "rate_429.db")
            try:
                conf_file = tmp / "telegram.conf"
                conf_file.write_text(
                    f'TELEGRAM_TOKEN="777014:SYNTHETIC_TOK_429"\n'
                    f'TELEGRAM_CHAT="555777"\n'
                    f'{mock_api.extra_conf_lines()}',
                    encoding="utf-8",
                )
                avatar_file = tmp / "avatar.jpg"
                avatar_file.write_bytes(b"\xff\xd8\xff\xe0avatar")
                c = harness.client()
                p = c.create_project(
                    title="Rate Limit & Avatar Guard",
                    goal="Honor retry_after and survive avatar timeout.",
                    developer_client="Antigravity",
                    remaining_items=["Step 1"],
                )

                # Wrap real stub so `-A` simulates a timeout (rc=124) while normal board sends succeed!
                wrapper_bin = tmp / "wrapped-tg"
                wrapper_bin.write_text(
                    textwrap.dedent(
                        f"""\
                        #!/usr/bin/env bash
                        for arg in "$@"; do
                          if [[ "$arg" == "-A" ]]; then
                            echo "Error: command timed out" >&2
                            exit 124
                          fi
                        done
                        exec {str(mock_api.cli_bin)!r} "$@"
                        """
                    ),
                    encoding="utf-8",
                )
                wrapper_bin.chmod(0o755)

                worker = TelegramStatusWorker(
                    harness.store,
                    config_path=os.path.relpath(conf_file, Path.cwd()),
                    telegram_bin=wrapper_bin,
                    avatar_path=avatar_file,
                    base_url_provider=lambda: "http://review.example.test:8765",
                    min_edit_interval_sec=0.0,
                    poll_timeout_sec=0,
                )
                self.assertTrue(worker.config_path.is_absolute())
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                self.assertGreater(worker._avatar_retry_after, time.monotonic() + 200.0)
                mid = int(harness.store.get_or_init_telegram_bot_state("777014")["active_message_id"])

                # `/status` for the SAME chat MUST preserve `_avatar_retry_after` (e.g. after timeout or 429 retry_after=600)
                # without re-uploading the avatar on the next outbound pass!
                worker._avatar_rate_limit_until = time.monotonic() + 600.0
                worker._avatar_retry_after = worker._avatar_rate_limit_until
                mock_api.push_updates(
                    [
                        {
                            "update_id": 899,
                            "message": {
                                "message_id": 899,
                                "from": {"id": 555777, "is_bot": False},
                                "chat": {"id": 555777, "type": "private"},
                                "text": "/status",
                            },
                        }
                    ]
                )
                self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 1)
                self.assertGreater(worker._avatar_retry_after, time.monotonic() + 550.0)
                av_calls_before = len([x for x in mock_api.calls if x["method"] == "setMyProfilePhoto"])
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                av_calls_after = len([x for x in mock_api.calls if x["method"] == "setMyProfilePhoto"])
                self.assertEqual(av_calls_after, av_calls_before)
                mid = int(harness.store.get_or_init_telegram_bot_state("777014")["active_message_id"])

                # Trigger 429 with retry_after=9 on getUpdates and editMessageText; capture logs!
                log_stream = io.StringIO()
                handler = logging.StreamHandler(log_stream)
                tg_logger = logging.getLogger("xreview.telegram")
                tg_logger.addHandler(handler)
                try:
                    mock_api.push_updates(
                        [
                            {
                                "update_id": 900,
                                "message": {
                                    "message_id": 900,
                                    "from": {"id": 555777, "is_bot": False},
                                    "chat": {"id": 555777, "type": "private"},
                                    "text": "SUPER_SECRET_USER_DM_PAYLOAD_DO_NOT_LOG",
                                },
                            }
                        ]
                    )
                    mock_api.set_fail_get_updates(
                        429,
                        "Too Many Requests: retry after 9",
                        retry_after=9,
                    )
                    self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 0)
                    self.assertGreaterEqual(worker._inbound_backoff_until, time.monotonic() + 8.0)
                    # Second immediate inbound call respects backoff without hitting Bot API!
                    calls_after_429 = len(mock_api.calls)
                    self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 0)
                    self.assertEqual(len(mock_api.calls), calls_after_429)

                    mock_api.set_fail_edit(
                        mid,
                        429,
                        "Too Many Requests: retry after 11",
                        retry_after=11,
                    )
                    c.update_project_progress(
                        p["project_id"],
                        actor="author",
                        expected_state_version=p["state_version"],
                        current_stage="Trigger 429 edit",
                    )
                    self.assertFalse(worker.run_outbound_step(ignore_debounce=True))
                    self.assertGreaterEqual(worker._outbound_backoff_until, time.monotonic() + 10.0)
                finally:
                    tg_logger.removeHandler(handler)
                self.assertNotIn("SUPER_SECRET_USER_DM_PAYLOAD_DO_NOT_LOG", log_stream.getvalue())
            finally:
                mock_api.close()
                harness.close()

    def test_dm_delivery_failure_403_and_429_never_blocks_channel_live_board_or_claims_dm_sent_and_429_finalize_halts_pass(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            mock_api = _MockTelegramBotBackend(tmp)
            harness = SwappableServerHarness(tmp / "dm_fail.db")
            try:
                conf_file = tmp / "telegram.conf"
                conf_file.write_text(
                    f'TELEGRAM_TOKEN="777025:SYNTHETIC_DM_FAIL"\n'
                    f'TELEGRAM_CHAT="-100666777"\n'
                    f'TELEGRAM_OWNER_ID="555999"\n'
                    f'{mock_api.extra_conf_lines()}',
                    encoding="utf-8",
                )
                c = harness.client()
                worker = TelegramStatusWorker(
                    harness.store,
                    config_path=conf_file,
                    telegram_bin=mock_api.cli_bin,
                    base_url_provider=lambda: "http://review.example.test:8765",
                    min_edit_interval_sec=0.0,
                    poll_timeout_sec=0,
                )

                # Simulate owner DM returning 403 (owner hasn't started DM yet) while channel accepts 200.
                mock_api.set_fail_send_chat("555999", 403, "Forbidden: bot can't initiate conversation with a user")
                q_proj = c.create_project(
                    title="Channel Question With Blocked DM",
                    goal="Keep channel board updating when DM fails.",
                    developer_client="Antigravity",
                    remaining_items=["S1"],
                    initial_turn={
                        "action": "ask_operator",
                        "summary_primary": "Продолжаем выкатку?",
                        "summary_next": "1 или 2",
                        "options": ["Да", "Нет"],
                    },
                )
                other_proj = c.create_project(
                    title="Parallel Active Project",
                    goal="Must keep updating channel board via editMessageText.",
                    developer_client="Antigravity",
                    remaining_items=["Work 1"],
                )

                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                dm_attempts_pass1 = [
                    x for x in mock_api.calls if x["method"] == "sendMessage" and x["fields"].get("chat_id") == "555999"
                ]
                # Strictly 1 DM attempt (NOT 2!) and honest channel hint (NOT claiming DM card was sent!).
                self.assertEqual(len(dm_attempts_pass1), 1)
                chan_card = [
                    x["fields"]["text"]
                    for x in mock_api.calls
                    if x["method"] == "sendMessage" and x["fields"].get("chat_id") == "-100666777"
                ][-1]
                self.assertNotIn("Карточка для ответа отправлена владельцу", chan_card)
                self.assertIn("открой личный диалог с ботом (/start)", chan_card)
                chan_mid = int(harness.store.get_or_init_telegram_bot_state("777025")["active_message_id"])

                # Three updates on `other_proj` MUST edit the channel board in-place without retrying blocked DM!
                cur_v = other_proj["state_version"]
                for step_n in (1, 2, 3):
                    upd = c.update_project_progress(
                        other_proj["project_id"],
                        actor="author",
                        expected_state_version=cur_v,
                        current_stage=f"Параллельный шаг №{step_n}",
                    )
                    cur_v = upd["project"]["state_version"]
                    self.assertTrue(worker.run_outbound_step(ignore_debounce=True))

                dm_attempts_after_edits = [
                    x for x in mock_api.calls if x["method"] == "sendMessage" and x["fields"].get("chat_id") == "555999"
                ]
                self.assertEqual(len(dm_attempts_after_edits), 1)
                chan_edits = [
                    x
                    for x in mock_api.calls
                    if x["method"] == "editMessageText" and x["fields"].get("message_id") == str(chan_mid)
                ]
                self.assertEqual(len(chan_edits), 3)
                self.assertIn("Параллельный шаг №3", chan_edits[-1]["fields"]["text"])

                # Also verify 429 on owner DM sets DM retry_after backoff (`>= 24s`) without blocking channel!
                worker._clear_dm_failure("555999")
                mock_api.set_fail_send_chat("555999", 429, "Too Many Requests: retry after 27", retry_after=27)
                c.update_project_progress(
                    other_proj["project_id"],
                    actor="author",
                    expected_state_version=cur_v,
                    current_stage="Параллельный шаг №4",
                )
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                self.assertGreaterEqual(
                    worker._dm_retry_after_by_chat.get("555999", 0.0),
                    time.monotonic() + 24.0,
                )
                mock_api.clear_fail_send_chat("555999")

                # Also verify 429 during finalization halts the rest of the pass immediately
                # and preserves `_force_fresh_board` until backoff expires!
                mock_api.set_fail_edit(chan_mid, 429, "Too Many Requests: retry after 42", retry_after=42)
                r_done1 = c.create_room(
                    title="Completion 1",
                    developer_client="Antigravity",
                    initial_turn={"summary_primary": "S1", "summary_next": "R1"},
                )
                c.join_room(r_done1["room_id"], client_name="Codex", role="reviewer", claim=True)
                c.send_turn(
                    r_done1["room_id"],
                    actor="reviewer",
                    expected_turn_seq=1,
                    action="done",
                    summary_primary="Done 1",
                    summary_next="Finished",
                )
                r_done2 = c.create_room(
                    title="Completion 2",
                    developer_client="Antigravity",
                    initial_turn={"summary_primary": "S2", "summary_next": "R2"},
                )
                c.join_room(r_done2["room_id"], client_name="Codex", role="reviewer", claim=True)
                c.send_turn(
                    r_done2["room_id"],
                    actor="reviewer",
                    expected_turn_seq=1,
                    action="done",
                    summary_primary="Done 2",
                    summary_next="Finished",
                )
                worker._force_fresh_board.set()
                calls_before_burst = len(mock_api.calls)
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                # Sent Completion 1, hit 429 when finalizing `chan_mid`, and IMMEDIATELY stopped before Completion 2!
                burst_calls = mock_api.calls[calls_before_burst:]
                self.assertEqual([x["method"] for x in burst_calls], ["sendMessage", "editMessageText"])
                self.assertFalse(worker.run_outbound_step(ignore_debounce=True))
            finally:
                mock_api.close()
                harness.close()

    def test_snapshot_bounded_event_cursor_never_skips_concurrent_pickup_timeout_or_misrenders_concurrent_approval(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            now = [40_000.0]
            mock_api = _MockTelegramBotBackend(tmp)
            harness = SwappableServerHarness(tmp / "snap_race.db", clock=lambda: now[0])
            try:
                conf_file = tmp / "telegram.conf"
                conf_file.write_text(
                    f'TELEGRAM_TOKEN="777026:SYNTHETIC_SNAP_RACE"\n'
                    f'TELEGRAM_CHAT="555026"\n'
                    f'{mock_api.extra_conf_lines()}',
                    encoding="utf-8",
                )
                c = harness.client()
                p_race = c.create_project(
                    title="Concurrent Approval Project",
                    goal="Never render reviewer approval as author closure.",
                    developer_client="Antigravity",
                    remaining_items=[],
                    done_items=["All done"],
                    final_review=True,
                    initial_turn={"summary_primary": "Final review", "summary_next": "Approve"},
                )
                pid_r = p_race["project_id"]
                rid_r = p_race["active_room"]["room_id"]
                c.join_project(pid_r, client_name="Codex", role="reviewer", claim=False)

                p_tmo = c.create_project(
                    title="Concurrent Pickup Timeout Project",
                    goal="Never skip pickup_timeout written right after snapshot.",
                    developer_client="Antigravity",
                    remaining_items=["S1"],
                    initial_turn={"summary_primary": "Open R1", "summary_next": "Pickup"},
                )
                rid_tmo = p_tmo["active_room"]["room_id"]

                worker = TelegramStatusWorker(
                    harness.store,
                    config_path=conf_file,
                    telegram_bin=mock_api.cli_bin,
                    base_url_provider=lambda: "http://review.example.test:8765",
                    min_edit_interval_sec=0.0,
                    poll_timeout_sec=0,
                )
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))

                # Push 64 non-alert progress events so the first batch hits the exact 64-event page boundary (`limit=64`),
                # and inject concurrent reviewer approval + 901s pickup_timeout right after `list_dashboard_snapshot`!
                noise_p = c.create_project(
                    title="Page Boundary Noise Project",
                    goal="Fill 64 non-alert events up to page boundary.",
                    developer_client="Antigravity",
                    remaining_items=["S1"],
                )
                noise_ver = noise_p["state_version"]
                for k in range(1, 65):
                    upd_n = c.update_project_progress(
                        noise_p["project_id"],
                        actor="author",
                        expected_state_version=noise_ver,
                        current_stage=f"Boundary step {k}",
                    )
                    noise_ver = upd_n["project"]["state_version"]

                orig_snap = harness.store.list_dashboard_snapshot
                injected = [False]

                def _snap_with_concurrent_writes() -> tuple[int, list[dict[str, Any]], list[dict[str, Any]]]:
                    res_snap = orig_snap()
                    if not injected[0]:
                        injected[0] = True
                        c.join_project(pid_r, client_name="Codex", role="reviewer", claim=True)
                        c.send_turn(
                            rid_r,
                            actor="reviewer",
                            expected_turn_seq=1,
                            action="done",
                            summary_primary="Одобрено ревьюером.",
                            summary_next="Готово.",
                        )
                        now[0] = 40_901.0
                        harness.store.check_expired_opponent_timeouts()
                    return res_snap

                sends_before = len([x for x in mock_api.calls if x["method"] == "sendMessage"])
                with patch.object(
                    harness.store,
                    "list_dashboard_snapshot",
                    side_effect=_snap_with_concurrent_writes,
                ):
                    self.assertTrue(worker.run_outbound_step(ignore_debounce=True))

                race_sends = [
                    x["fields"]["text"]
                    for x in mock_api.calls
                    if x["method"] == "sendMessage"
                ][sends_before:]
                self.assertTrue(any("одобрено ревьюером" in s.lower() for s in race_sends))
                self.assertFalse(any("закрыто автором" in s.lower() for s in race_sends))
                pickup_alerts = [body for body in race_sends if "не подтвердил начало работы" in body]
                self.assertEqual(len(pickup_alerts), 1)
                self.assertIn(f"/p/{p_tmo['project_id']}", pickup_alerts[0])
                self.assertNotIn("progress", pickup_alerts[0])
                self.assertIsNotNone(c.get_room(rid_tmo)["timeout_kind"])
            finally:
                mock_api.close()
                harness.close()

    def test_legacy_sqlite_migration_reconstructs_waiting_pickup_and_sse_replay_matches_live_get(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            mig_db = tmp / "legacy_pre_tg.db"
            boot_store = ReviewStore(mig_db, clock=lambda: 1000.0)

            # Case A: web-created project at t=1000 where author ONLY ran `join --no-claim` at t=1025 (no progress, no review).
            p_pre_r1 = boot_store.create_project(
                {
                    "title": "Web Project Joined Without Claim",
                    "goal": "Author name alone must not look like working.",
                    "created_by": "operator",
                    "remaining_items": ["S1"],
                }
            )
            pid_pre_r1 = p_pre_r1["project_id"]
            boot_store._clock = lambda: 1025.0
            boot_store.join_project(pid_pre_r1, {"client_name": "Antigravity", "role": "author", "claim": False})

            # Case A2: author-created CLI project at t=1000 (`developer_client` present at creation, no review yet).
            boot_store._clock = lambda: 1000.0
            p_cli_r0 = boot_store.create_project(
                {
                    "title": "Author Created Project Before R1",
                    "goal": "Author-created project starts working at creation.",
                    "developer_client": "Antigravity",
                    "remaining_items": ["S1"],
                }
            )
            pid_cli_r0 = p_cli_r0["project_id"]

            # Case B: finished Review #1 (`done` at t=1000) + operator message at t=1050 (no author progress).
            boot_store._clock = lambda: 1000.0
            p_wait = boot_store.create_project(
                {
                    "title": "Legacy Waiting Pickup",
                    "goal": "Reconstruct waiting_pickup after done + operator msg.",
                    "developer_client": "Antigravity",
                    "remaining_items": ["S1", "S2"],
                    "initial_turn": {"summary_primary": "S1", "summary_next": "Review"},
                }
            )
            pid_wait = p_wait["project_id"]
            rid_wait = p_wait["active_room"]["room_id"]
            boot_store.join_project(pid_wait, {"client_name": "Codex", "role": "reviewer", "claim": True})
            boot_store.add_turn(
                rid_wait,
                {
                    "actor": "reviewer",
                    "expected_turn_seq": 1,
                    "action": "done",
                    "summary_primary": "Approved S1.",
                    "summary_next": "Develop S2.",
                },
            )
            boot_store._clock = lambda: 1050.0
            op_res = boot_store.add_project_operator_message(
                pid_wait, {"text": "Operator note between reviews"}
            )
            op_ev_seq = int(op_res["project"]["event_seq"])

            # Case C: finished Review #1 (`done` at t=1000) + real author `project_progress` at t=1080.
            boot_store._clock = lambda: 1000.0
            p_work = boot_store.create_project(
                {
                    "title": "Legacy Working Author",
                    "goal": "Reconstruct working from project_progress.",
                    "developer_client": "Antigravity",
                    "remaining_items": ["S1", "S2"],
                    "initial_turn": {"summary_primary": "S1", "summary_next": "Review"},
                }
            )
            pid_work = p_work["project_id"]
            rid_work = p_work["active_room"]["room_id"]
            boot_store.join_project(pid_work, {"client_name": "Codex", "role": "reviewer", "claim": True})
            boot_store.add_turn(
                rid_work,
                {
                    "actor": "reviewer",
                    "expected_turn_seq": 1,
                    "action": "done",
                    "summary_primary": "Approved S1.",
                    "summary_next": "Develop S2.",
                },
            )
            boot_store._clock = lambda: 1080.0
            boot_store.update_project_progress(
                pid_work,
                {
                    "actor": "author",
                    "expected_state_version": 2,
                    "current_stage": "Author working on S2",
                },
            )

            # Case D: standalone room with reviewer `ask_operator` on Turn #2 + operator answer for `reviewer` at t=1000.
            boot_store._clock = lambda: 1000.0
            solo_q = boot_store.create_room(
                {
                    "title": "Legacy Standalone Reviewer Question",
                    "developer_client": "Antigravity",
                    "initial_turn": {"summary_primary": "Turn 1", "summary_next": "Review"},
                }
            )
            solo_qid = solo_q["room_id"]
            boot_store.join_room(solo_qid, {"client_name": "Codex", "role": "reviewer", "claim": True})
            boot_store.add_turn(
                solo_qid,
                {
                    "actor": "reviewer",
                    "expected_turn_seq": 1,
                    "action": "ask_operator",
                    "summary_primary": "Need operator decision.",
                    "summary_next": "Reply for reviewer.",
                },
            )
            solo_op_res = boot_store.add_operator_message(
                solo_qid,
                {"text": "Approved for reviewer", "target_role": "reviewer"},
            )
            solo_op_ev_seq = int(solo_op_res["room"]["event_seq"])

            # Strip post-migration columns AND strip new snapshot keys from `room_events` to emulate pre-Telegram DB!
            raw_conn = sqlite3.connect(str(mig_db))
            try:
                cols = [r[1] for r in raw_conn.execute("PRAGMA table_info(projects)").fetchall()]
                keep_cols = [
                    c_name
                    for c_name in cols
                    if c_name
                    not in (
                        "dev_work_state",
                        "dev_state_updated_at",
                        "last_model_activity_at",
                        "dev_wait_after_op_msg_id",
                        "external_wait_answered",
                        "external_wait_answer_at",
                    )
                ]
                col_csv = ", ".join(keep_cols)
                raw_conn.executescript(
                    f"""
                    CREATE TABLE projects_legacy AS SELECT {col_csv} FROM projects;
                    DROP TABLE projects;
                    ALTER TABLE projects_legacy RENAME TO projects;
                    """
                )
                for ev_s, ps_raw in raw_conn.execute(
                    "SELECT event_seq, project_snapshot_json FROM room_events WHERE project_snapshot_json IS NOT NULL"
                ).fetchall():
                    ps_obj = json.loads(ps_raw)
                    for drop_k in (
                        "dev_work_state",
                        "dev_state_updated_at",
                        "last_model_activity_at",
                        "activity_state",
                        "last_activity_at",
                        "silence_episode_anchor",
                    ):
                        ps_obj.pop(drop_k, None)
                    raw_conn.execute(
                        "UPDATE room_events SET project_snapshot_json = ? WHERE event_seq = ?",
                        (json.dumps(ps_obj), ev_s),
                    )
                for ev_s, rs_raw in raw_conn.execute(
                    "SELECT event_seq, snapshot_json FROM room_events WHERE snapshot_json IS NOT NULL"
                ).fetchall():
                    rs_obj = json.loads(rs_raw)
                    for drop_rk in (
                        "operator_answered",
                        "operator_answer_msg_id",
                        "operator_answer_at",
                        "activity_state",
                        "last_activity_at",
                        "silence_episode_anchor",
                    ):
                        rs_obj.pop(drop_rk, None)
                    raw_conn.execute(
                        "UPDATE room_events SET snapshot_json = ? WHERE event_seq = ?",
                        (json.dumps(rs_obj), ev_s),
                    )
                raw_conn.commit()
            finally:
                raw_conn.close()

            mig_now = [1905.0]  # 905s after t=1000 (>=900s pickup timeout), but only 855s after t=1050 operator_message!
            migrated_store = ReviewStore(mig_db, clock=lambda: mig_now[0])
            self.assertEqual(migrated_store.get_project(pid_pre_r1)["dev_work_state"], "waiting_pickup")
            self.assertEqual(migrated_store.get_project(pid_pre_r1)["activity_state"], "stalled")
            self.assertEqual(migrated_store.get_project(pid_cli_r0)["dev_work_state"], "working")
            self.assertEqual(migrated_store.get_project(pid_cli_r0)["activity_state"], "working")

            got_wait = migrated_store.get_project(pid_wait)
            self.assertEqual(got_wait["dev_work_state"], "waiting_pickup")
            self.assertEqual(got_wait["last_activity_at"], 1000.0)
            self.assertEqual(got_wait["activity_state"], "stalled")

            # Replaying historical SSE snapshot at `op_ev_seq` MUST match live GET (`last_activity_at == 1000.0`, `stalled`)!
            _, _, _, replayed_evs = migrated_store.events_since_or_reset(
                op_ev_seq - 1, project_id=pid_wait, include_turns=True
            )
            replayed_wait = [e["project"] for e in replayed_evs if e.get("event_seq") == op_ev_seq][0]
            self.assertEqual(replayed_wait["last_activity_at"], 1000.0)
            self.assertEqual(replayed_wait["activity_state"], "stalled")

            got_work = migrated_store.get_project(pid_work)
            self.assertEqual(got_work["dev_work_state"], "working")
            self.assertEqual(got_work["activity_state"], "working")
            self.assertEqual(got_work["last_activity_at"], 1080.0)

            # Standalone room historical SSE replay before & after 900s pickup timeout MUST reconstruct `operator_answered=True`!
            mig_now[0] = 1100.0
            self.assertTrue(migrated_store.get_room(solo_qid)["operator_answered"])
            self.assertEqual(migrated_store.get_room(solo_qid)["activity_state"], "waiting_operator_pickup")
            _, _, _, solo_replayed_1100 = migrated_store.events_since_or_reset(
                solo_op_ev_seq - 1, room_id=solo_qid, include_turns=True
            )
            rep_room_1100 = [e["room"] for e in solo_replayed_1100 if e.get("event_seq") == solo_op_ev_seq][0]
            self.assertTrue(rep_room_1100["operator_answered"])
            self.assertEqual(rep_room_1100["activity_state"], "waiting_operator_pickup")

            mig_now[0] = 1905.0
            self.assertEqual(migrated_store.get_room(solo_qid)["activity_state"], "stalled")
            _, _, _, solo_replayed_1905 = migrated_store.events_since_or_reset(
                solo_op_ev_seq - 1, room_id=solo_qid, include_turns=True
            )
            rep_room_1905 = [e["room"] for e in solo_replayed_1905 if e.get("event_seq") == solo_op_ev_seq][0]
            self.assertTrue(rep_room_1905["operator_answered"])
            self.assertEqual(rep_room_1905["activity_state"], "stalled")

    def test_progress_heartbeat_emits_sse_recovery_and_wait_external_works_even_without_author_name(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            hb_now = [10_000.0]
            harness = SwappableServerHarness(tmp / "hb_wait_ext.db", clock=lambda: hb_now[0])
            try:
                c = harness.client()
                # 1) Web-created project WITHOUT `developer_client`: `progress --wait-external` before `join`
                #    MUST stay `listening_idle` (NOT `waiting_pickup` / false `stalled` at +905s)!
                web_p = harness.store.create_project(
                    {
                        "title": "Unnamed Author External Wait",
                        "goal": "Respect explicit waiting_external before join.",
                        "created_by": "operator",
                        "remaining_items": ["Bench step"],
                    }
                )
                wpid = web_p["project_id"]
                self.assertEqual(web_p["developer_client"], "")
                parked_unnamed = c.update_project_progress(
                    wpid,
                    actor="author",
                    expected_state_version=web_p["state_version"],
                    current_stage="Waiting for external build",
                    wait_external=True,
                )["project"]
                self.assertEqual(parked_unnamed["developer_client"], "")
                self.assertEqual(parked_unnamed["dev_work_state"], "waiting_external")
                self.assertEqual(parked_unnamed["activity_state"], "listening_idle")
                hb_now[0] = 10_950.0
                self.assertEqual(c.get_project(wpid)["activity_state"], "listening_idle")

                # 2) Same-text `progress` heartbeat pushes SSE recovery from `stalled` -> `working`,
                #    while true idempotent `request_id` replay does NOT bump timestamp!
                hp = c.create_project(
                    title="Heartbeat Project",
                    goal="Test heartbeat SSE vs replay.",
                    developer_client="Antigravity",
                    remaining_items=["Step 1"],
                )
                hpid = hp["project_id"]
                p_w1 = c.update_project_progress(
                    hpid,
                    actor="author",
                    expected_state_version=hp["state_version"],
                    current_stage="Long compile",
                    request_id="req-hb-1",
                )["project"]
                seq1 = p_w1["event_seq"]
                ver1 = p_w1["state_version"]

                hb_now[0] = 13_000.0
                self.assertEqual(c.get_project(hpid)["activity_state"], "stalled")
                rep = c.update_project_progress(
                    hpid,
                    actor="author",
                    expected_state_version=hp["state_version"],
                    current_stage="Long compile",
                    request_id="req-hb-1",
                )
                self.assertTrue(rep["replayed"])
                self.assertEqual(c.get_project(hpid)["activity_state"], "stalled")

                hb_res = c.update_project_progress(
                    hpid,
                    actor="author",
                    expected_state_version=ver1,
                    current_stage="Long compile",
                    request_id="req-hb-2",
                )
                self.assertFalse(hb_res["replayed"])
                self.assertFalse(hb_res["changed"])
                self.assertGreater(hb_res["project"]["event_seq"], seq1)
                self.assertEqual(hb_res["project"]["activity_state"], "working")
                self.assertEqual(hb_res["project"]["last_activity_at"], 13_000.0)
            finally:
                harness.close()

    def test_progress_contract_rejects_wait_external_in_both_room_kinds_and_isolates_v1_journal_state_dir(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            harness = SwappableServerHarness(tmp / "prog_contract.db")
            try:
                c = harness.client()
                solo_r = c.create_room(
                    title="Room Contract",
                    developer_client="Antigravity",
                    initial_turn={"summary_primary": "Open solo", "summary_next": "Review"},
                )
                resp_bad_we = harness.app.dispatch(
                    "POST",
                    f"/api/rooms/{solo_r['room_id']}/progress",
                    {"Host": "127.0.0.1:8765", "Content-Type": "application/json"},
                    json.dumps(
                        {"actor": "reviewer", "expected_turn_seq": 1, "wait_external": True}
                    ).encode("utf-8"),
                )
                self.assertEqual(resp_bad_we.status, 400)
                with self.assertRaises(ValueError):
                    self._run_cli_with_harness(
                        harness,
                        tmp / "cfg-we",
                        [
                            "progress",
                            "--room",
                            f"http://127.0.0.1:8765/r/{solo_r['room_id']}",
                            "--role",
                            "reviewer",
                            "--expected-seq",
                            "1",
                            "--wait-external",
                        ],
                    )
                self.assertEqual(c.get_room(solo_r["room_id"])["work_state"], "handed_off")

                proj_room_contract = c.create_project(
                    title="Project Room Contract",
                    goal="Reject wait_external in active project review room.",
                    developer_client="Antigravity",
                    remaining_items=["S1"],
                    initial_turn={"summary_primary": "Open R1", "summary_next": "Review"},
                )
                pr_pid = proj_room_contract["project_id"]
                pr_rid = proj_room_contract["active_room"]["room_id"]
                c.join_project(pr_pid, client_name="Codex", role="reviewer", claim=False)
                resp_bad_pwe = harness.app.dispatch(
                    "POST",
                    f"/api/projects/{pr_pid}/progress",
                    {"Host": "127.0.0.1:8765", "Content-Type": "application/json"},
                    json.dumps(
                        {
                            "actor": "reviewer",
                            "room_id": pr_rid,
                            "expected_turn_seq": 1,
                            "wait_external": True,
                        }
                    ).encode("utf-8"),
                )
                self.assertEqual(resp_bad_pwe.status, 400)
                with self.assertRaises(ValueError):
                    self._run_cli_with_harness(
                        harness,
                        tmp / "cfg-pwe",
                        [
                            "progress",
                            "--project",
                            f"http://127.0.0.1:8765/p/{pr_pid}",
                            "--room-id",
                            pr_rid,
                            "--role",
                            "reviewer",
                            "--expected-seq",
                            "1",
                            "--wait-external",
                        ],
                    )
                self.assertEqual(c.get_room(pr_rid)["work_state"], "handed_off")
                self.assertEqual(c.get_project(pr_pid)["activity_state"], "waiting_pickup")

                # Isolate BOTH journal creation and CLI replay against an external XREVIEW_STATE_DIR!
                hp = c.create_project(
                    title="Journal Upgrade Project",
                    goal="Preserve V1 request_id digest.",
                    developer_client="Antigravity",
                    remaining_items=["S1"],
                )
                hpid = hp["project_id"]
                ver1 = hp["state_version"]
                v1_cfg = tmp / "cfg-v1-journal"
                v1_intent = {
                    "op": "project_progress",
                    "server": "http://127.0.0.1:8765",
                    "project_id": hpid,
                    "room_id": None,
                    "role": "developer",
                    "expected_turn_seq": None,
                    "expected_state_version": ver1,
                    "subtask": None,
                    "current_stage": "V1 journal stage",
                    "goal": None,
                    "goal_spec": None,
                    "artifacts": None,
                    "outcomes": None,
                    "steps": None,
                    "step_updates": None,
                    "empty_roadmap": False,
                    "findings": None,
                    "done_items": None,
                    "remaining_items": None,
                    "deferred_items": None,
                    "final_review": None,
                    "claim": True,
                    "client": None,
                    "session": "v1sess",
                }
                with patch.dict(
                    os.environ,
                    {
                        "XREVIEW_CONFIG_DIR": str(v1_cfg),
                        "XREVIEW_STATE_DIR": str(v1_cfg / "state"),
                    },
                    clear=False,
                ):
                    rid_v1, _, _ = cli.acquire_durable_request_id(
                        intent=v1_intent,
                        explicit_request_id=None,
                        prefix="prog",
                        config_dir=v1_cfg,
                        session_id="v1sess",
                        server_url="http://127.0.0.1:8765",
                        room_id=hpid,
                        canonical_role="developer",
                        fresh_request=False,
                    )
                rc_v2, docs_v2 = self._run_cli_with_harness(
                    harness,
                    v1_cfg,
                    [
                        "progress",
                        "--project",
                        f"http://127.0.0.1:8765/p/{hpid}",
                        "--role",
                        "author",
                        "--expected-state-version",
                        str(ver1),
                        "--current-stage",
                        "V1 journal stage",
                        "--session",
                        "v1sess",
                    ],
                )
                self.assertEqual(rc_v2, 0)
                self.assertEqual(docs_v2[-1]["request_id"], rid_v1)
            finally:
                harness.close()

    def test_stall_episode_deduplicates_audible_alert_across_both_timeout_orderings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            for order_mode in ("timeout_event_first", "dynamic_scan_first"):
                st_now = [30_000.0]
                (tmp / f"dedup_{order_mode}").mkdir(parents=True, exist_ok=True)
                mock_api = _MockTelegramBotBackend(tmp / f"dedup_{order_mode}")
                h_dedup = SwappableServerHarness(
                    tmp / f"dedup_{order_mode}.db",
                    clock=lambda: st_now[0],
                )
                try:
                    conf_d = tmp / f"dedup_{order_mode}.conf"
                    conf_d.write_text(
                        f'TELEGRAM_TOKEN="777020:SYNTHETIC_DEDUP"\n'
                        f'TELEGRAM_CHAT="555888"\n'
                        f'{mock_api.extra_conf_lines()}',
                        encoding="utf-8",
                    )
                    cd = h_dedup.client()
                    cd.create_project(
                        title=f"Dedup {order_mode}",
                        goal="Single audible alert at 905s.",
                        developer_client="Antigravity",
                        remaining_items=["S1"],
                        initial_turn={"summary_primary": "Open R1", "summary_next": "Pickup"},
                    )
                    w_dedup = TelegramStatusWorker(
                        h_dedup.store,
                        config_path=conf_d,
                        telegram_bin=mock_api.cli_bin,
                        base_url_provider=lambda: "http://review.example.test:8765",
                        min_edit_interval_sec=0.0,
                        poll_timeout_sec=0,
                    )
                    self.assertTrue(w_dedup.run_outbound_step(ignore_debounce=True))
                    st_now[0] = 30_905.0
                    if order_mode == "timeout_event_first":
                        self.assertEqual(len(h_dedup.store.check_expired_opponent_timeouts()), 1)
                        w_dedup.run_outbound_step(ignore_debounce=True)
                        w_dedup.run_outbound_step(ignore_debounce=True)
                    else:
                        with patch.object(
                            h_dedup.store,
                            "check_expired_opponent_timeouts",
                            return_value=[],
                        ):
                            w_dedup.run_outbound_step(ignore_debounce=True)
                        self.assertEqual(len(h_dedup.store.check_expired_opponent_timeouts()), 1)
                        w_dedup.run_outbound_step(ignore_debounce=True)
                    total_sends = len([x for x in mock_api.calls if x["method"] == "sendMessage"])
                    self.assertEqual(total_sends, 2, msg=f"Failed dedup for {order_mode}")
                finally:
                    mock_api.close()
                    h_dedup.close()

    def test_ui_activity_parity_at_zero_reviews_unnamed_wait_external_presence_sync_and_pairing_banner(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            board_idle_html, _ = render_live_board_section_html(
                projects=[
                    {
                        "project_id": "p-idle",
                        "title": "Idle External Wait",
                        "status": "active",
                        "phase": "developing",
                        "activity_state": "listening_idle",
                        "ball_holder": "operator",
                        "developer_client": "",
                        "last_activity_at": 10_000.0,
                    }
                ],
                rooms=[],
                base_url="http://review.example.test:8765",
                now_ts=10_000.0,
                max_budget_chars=2000,
            )
            self.assertIn("Ждут события", board_idle_html)
            self.assertIn("Автор", board_idle_html)
            self.assertNotIn("Ждут начала работы", board_idle_html)

            node_bin = shutil.which("node")
            if node_bin is not None:
                script_start = DASHBOARD_HTML.index("<script>") + len("<script>")
                script_end = DASHBOARD_HTML.rindex("</script>")
                ui_js_path = tmp / "ui_parity.js"
                ui_js_path.write_text(DASHBOARD_HTML[script_start:script_end], encoding="utf-8")

                probe_js = tmp / "probe_parity_and_sync.js"
                probe_js.write_text(
                    textwrap.dedent(
                        """\
                        const fs = require("fs");
                        const vm = require("vm");
                        const assert = require("assert");

                        const uiCode = fs.readFileSync(process.argv[2], "utf8");
                        let fakeNowMs = 2_000_000_000;
                        class FakeDate extends Date {
                          static now() { return fakeNowMs; }
                        }
                        class Element {
                          constructor(tag) {
                            this.tagName = tag.toUpperCase();
                            this.id = "";
                            this.className = "";
                            this._text = "";
                            this.children = [];
                            this.dataset = {};
                            this.style = {};
                            this.listeners = {};
                            const self = this;
                            this.classList = {
                              add(c) { self.className = (self.className + " " + c).trim(); },
                              remove(c) { self.className = self.className.split(/\\s+/).filter(x => x && x !== c).join(" "); }
                            };
                          }
                          set textContent(v) { this._text = String(v ?? ""); this.children = []; }
                          get textContent() {
                            return this._text + this.children.map(c => c.textContent).join(" ");
                          }
                          append(...ns) { for (const n of ns) this.children.push(n); }
                          appendChild(n) { this.children.push(n); return n; }
                          replaceChildren(...ns) { this.children = [...ns]; this._text = ""; }
                          addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
                        }
                        const byId = {
                          homeBtn: new Element("button"),
                          topCountTag: new Element("span"),
                          topRoomRoles: new Element("span"),
                          ssePill: new Element("span"),
                          sseText: new Element("span"),
                          appRoot: new Element("main"),
                        };
                        let activeES = null;
                        const bindPosts = [];
                        let tgResp = {
                          enabled: true,
                          configured: true,
                          chat_id: "",
                          chat_locked: false,
                          owner_user_id: "",
                          pair_code: "ab12cd34ef",
                          pending_candidates: [
                            { chat_id: "-100333", chat_type: "channel", chat_title: "Anon Channel", from_user_id: "", from_label: "" },
                            { chat_id: "555111", chat_type: "private", chat_title: "Owner", from_user_id: "555111", from_label: "Owner" }
                          ]
                        };
                        class FakeEventSource {
                          constructor(url) { this.url = url; this.handlers = {}; activeES = this; }
                          addEventListener(t, fn) { (this.handlers[t] = this.handlers[t] || []).push(fn); }
                          emit(t, obj) { for (const fn of (this.handlers[t] || [])) fn({ data: JSON.stringify(obj) }); }
                          close() {}
                        }
                        const sandbox = {
                          window: { location: { pathname: "/", origin: "http://example.test:8765" }, history: { pushState() {} }, addEventListener() {} },
                          document: {
                            title: "",
                            body: new Element("body"),
                            activeElement: null,
                            createElement(t) { return new Element(t); },
                            getElementById(id) { return byId[id] || null; },
                            querySelectorAll() { return []; },
                          },
                          navigator: { clipboard: { async writeText() {} } },
                          EventSource: FakeEventSource,
                          fetch: async (url, opts) => {
                            if (url === "/api/telegram") {
                              return { ok: true, status: 200, async json() { return { telegram: tgResp }; } };
                            }
                            if (url === "/api/telegram/bind") {
                              const body = JSON.parse((opts && opts.body) || "{}");
                              bindPosts.push(body);
                              tgResp = {
                                ...tgResp,
                                chat_id: body.chat_id || tgResp.chat_id,
                                chat_locked: Boolean(body.chat_id || tgResp.chat_id),
                                owner_user_id: body.owner_user_id || tgResp.owner_user_id,
                              };
                              return { ok: true, status: 200, async json() { return { telegram: tgResp }; } };
                            }
                            return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
                          },
                          setInterval: () => 1,
                          setTimeout: () => 1,
                          Date: FakeDate,
                          Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent,
                        };
                        vm.createContext(sandbox);
                        vm.runInContext(uiCode, sandbox);

                        // Unnamed author with `waiting_external` MUST stay `listening_idle` even after 905s!
                        const stUnnamedExt = sandbox.resolveProjectActivityState({
                          project_id: "pun",
                          status: "active",
                          phase: "developing",
                          developer_client: "",
                          dev_work_state: "waiting_external",
                          external_wait_answered: false,
                          review_count: 0,
                          updated_at: 1000,
                          server_now: 1950,
                          stall_threshold_sec: 1800,
                          pickup_timeout_sec: 900,
                          remaining_items: ["S1"]
                        });
                        assert.strictEqual(stUnnamedExt, "listening_idle");
                        const descUnnamedExt = sandbox.describeProjectStatus({
                          project_id: "pun",
                          status: "active",
                          phase: "developing",
                          developer_client: "",
                          dev_work_state: "waiting_external",
                          external_wait_answered: false,
                          review_count: 0,
                          updated_at: 1000,
                          server_now: 1950,
                          stall_threshold_sec: 1800,
                          pickup_timeout_sec: 900,
                          remaining_items: ["S1"]
                        });
                        assert(descUnnamedExt.badge.includes("Ожидание события на listen"));

                        // Unnamed author after external answer + normal `progress` (`dev_work_state: "working"`)
                        // MUST show working (`tone-dev`) rather than "Ждёт подключения автора", and stalled (NOT "Не подхвачено") at +1805s!
                        const descUnnamedWork = sandbox.describeProjectStatus({
                          project_id: "pun-w",
                          status: "active",
                          phase: "developing",
                          developer_client: "",
                          dev_work_state: "working",
                          review_count: 0,
                          updated_at: 1000,
                          last_model_activity_at: 1000,
                          server_now: 1050,
                          stall_threshold_sec: 1800,
                          pickup_timeout_sec: 900,
                          remaining_items: ["S1"]
                        });
                        assert.strictEqual(descUnnamedWork.tone, "tone-dev");
                        assert(!descUnnamedWork.badge.includes("Ждёт подключения"), "Working unnamed project must not show waiting for author join");
                        const descUnnamedWorkStall = sandbox.describeProjectStatus({
                          project_id: "pun-w",
                          status: "active",
                          phase: "developing",
                          developer_client: "",
                          dev_work_state: "working",
                          review_count: 0,
                          updated_at: 1000,
                          last_model_activity_at: 1000,
                          server_now: 2805,
                          stall_threshold_sec: 1800,
                          pickup_timeout_sec: 900,
                          remaining_items: ["S1"]
                        });
                        assert(!descUnnamedWorkStall.badge.includes("Не подхвачено"), "Stalled working unnamed project must not say unpicked");

                        const stWork0 = sandbox.resolveProjectActivityState({
                          project_id: "p0",
                          status: "active",
                          phase: "developing",
                          developer_client: "Antigravity",
                          dev_work_state: "working",
                          review_count: 0,
                          updated_at: 1000,
                          last_model_activity_at: 1000,
                          server_now: 1010,
                          stall_threshold_sec: 1800,
                          pickup_timeout_sec: 900,
                          remaining_items: []
                        });
                        assert.strictEqual(stWork0, "working");
                        const descWork0 = sandbox.describeProjectStatus({
                          project_id: "p0",
                          status: "active",
                          phase: "developing",
                          developer_client: "Antigravity",
                          dev_work_state: "working",
                          review_count: 0,
                          updated_at: 1000,
                          last_model_activity_at: 1000,
                          server_now: 1010,
                          stall_threshold_sec: 1800,
                          pickup_timeout_sec: 900,
                          remaining_items: []
                        });
                        assert.strictEqual(descWork0.tone, "tone-dev");

                        (async () => {
                          await new Promise(r => setTimeout(r, 15));
                          activeES.emit("snapshot", {
                            event_seq: 1,
                            rooms: [{
                              room_id: "solo1",
                              title: "Solo Room",
                              ball: "reviewer",
                              work_state: "in_progress",
                              turn_count: 1,
                              developer_client: "Antigravity",
                              reviewer_client: "Codex",
                              cli_author_connected: false,
                              cli_reviewer_connected: false,
                              ball_activity_at: 1000,
                              updated_at: 1000,
                              server_now: 1010,
                              stall_threshold_sec: 1800,
                              pickup_timeout_sec: 900,
                              event_seq: 1
                            }],
                            projects: [{
                              project_id: "psync",
                              title: "SSE Sync Project",
                              goal: "Check presence_sync server_now",
                              status: "active",
                              phase: "developing",
                              developer_client: "Antigravity",
                              dev_work_state: "working",
                              review_count: 1,
                              updated_at: 1000,
                              last_model_activity_at: 1000,
                              last_activity_at: 1000,
                              server_now: 1010,
                              stall_threshold_sec: 1800,
                              pickup_timeout_sec: 900,
                              remaining_items: ["S1"],
                              event_seq: 1
                            }]
                          });
                          assert(byId.appRoot.textContent.includes("/bind ab12cd34ef"), "Pairing banner must display /bind code");
                          assert(byId.appRoot.textContent.includes("В работе: 1"), "Initial state must be working");

                          // Click "Выбрать канал для табло" on anonymous channel candidate (`from_user_id == ""`) -> MUST POST chat_id without owner_user_id!
                          function findBtnByText(node, label) {
                            if (!node) return null;
                            if (node.tagName === "BUTTON" && node.textContent.includes(label)) return node;
                            for (const ch of (node.children || [])) {
                              const found = findBtnByText(ch, label);
                              if (found) return found;
                            }
                            return null;
                          }
                          const chanBtn = findBtnByText(byId.appRoot, "Выбрать канал для табло");
                          assert(chanBtn, "Anonymous channel button must be rendered");
                          for (const fn of (chanBtn.listeners.click || [])) await fn();
                          assert.strictEqual(bindPosts.length, 1, "Clicking anonymous channel button must send POST /api/telegram/bind");
                          assert.strictEqual(bindPosts[0].chat_id, "-100333");
                          assert.strictEqual(bindPosts[0].owner_user_id, "");
                          assert(!byId.appRoot.textContent.includes("до подтверждения владельца"), "Locked channel banner must not claim zero outbound before owner bind");

                          // Now click "Подтвердить владельца" on private candidate -> MUST preserve channel `-100333` while confirming owner `555111`!
                          const ownerBtn = findBtnByText(byId.appRoot, "Подтвердить владельца");
                          assert(ownerBtn, "Confirm owner button must be rendered after channel is locked");
                          for (const fn of (ownerBtn.listeners.click || [])) await fn();
                          assert.strictEqual(bindPosts.length, 2);
                          assert.strictEqual(bindPosts[1].chat_id, "-100333");
                          assert.strictEqual(bindPosts[1].owner_user_id, "555111");

                          activeES.emit("presence_sync", {
                            server_now: 2850,
                            projects: [{ project_id: "psync", cli_author_connected: false, cli_reviewer_connected: true }],
                            rooms: [{ room_id: "solo1", cli_author_connected: true, cli_reviewer_connected: true }]
                          });
                          assert(byId.appRoot.textContent.includes("Замерло: 1"), "presence_sync server_now must update stalled status immediately");
                        })().catch(err => { console.error(err); process.exit(1); });
                        """
                    ),
                    encoding="utf-8",
                )
                proc = subprocess.run(
                    [node_bin, str(probe_js), str(ui_js_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_concurrent_destination_switch_never_leaks_old_channel_message_id_with_distinct_or_same_ids(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            for same_msg_id in (False, True):
                sub_dir = tmp / ("same_id" if same_msg_id else "diff_id")
                sub_dir.mkdir(parents=True, exist_ok=True)
                mock_api = _MockTelegramBotBackend(sub_dir)
                harness = SwappableServerHarness(sub_dir / "switch.db")
                try:
                    conf_file = sub_dir / "telegram.conf"
                    conf_file.write_text(
                        f'TELEGRAM_TOKEN="777040:SYNTHETIC_SWITCH"\n'
                        f'{mock_api.extra_conf_lines()}',
                        encoding="utf-8",
                    )
                    harness.store.bind_telegram_owner_and_chat(
                        "777040",
                        chat_id="-100111",
                        owner_user_id="555111",
                    )
                    c = harness.client()
                    live_p = c.create_project(
                        title="Ongoing Board Project",
                        goal="Verify subsequent edits target channel B only.",
                        developer_client="Antigravity",
                        remaining_items=["W1"],
                    )
                    worker = TelegramStatusWorker(
                        harness.store,
                        config_path=conf_file,
                        telegram_bin=mock_api.cli_bin,
                        base_url_provider=lambda: "http://review.example.test:8765",
                        min_edit_interval_sec=0.0,
                        poll_timeout_sec=0,
                    )
                    self.assertTrue(worker.run_outbound_step(ignore_debounce=True))

                    # Queue two completions back-to-back.
                    for idx_c in (1, 2):
                        rc_i = c.create_room(
                            title=f"Switch Completion {idx_c}",
                            developer_client="Antigravity",
                            initial_turn={"summary_primary": f"S{idx_c}", "summary_next": "R"},
                        )
                        c.join_room(rc_i["room_id"], client_name="Codex", role="reviewer", claim=True)
                        c.send_turn(
                            rc_i["room_id"],
                            actor="reviewer",
                            expected_turn_seq=1,
                            action="done",
                            summary_primary=f"Finished {idx_c}",
                            summary_next="Done",
                        )

                    orig_runner = worker._cli_runner
                    switched = [False]

                    def _runner_switching_mid_send(cmd: list[str], stdin_text: str | None, timeout_sec: float):
                        res_r = orig_runner(cmd, stdin_text, timeout_sec)
                        if (
                            not switched[0]
                            and "-c" in cmd
                            and cmd[cmd.index("-c") + 1] == "-100111"
                            and stdin_text
                            and "Switch Completion 1" in stdin_text
                        ):
                            switched[0] = True
                            if same_msg_id:
                                # Rewind mock backend counter so channel B gets the EXACT SAME message_id (102) as channel A!
                                def _rewind(d: dict[str, Any]) -> None:
                                    d["next_message_id"] = int(d["next_message_id"]) - 1

                                mock_api._mutate(_rewind)
                            harness.store.bind_telegram_owner_and_chat(
                                "777040",
                                chat_id="-100222",
                                owner_user_id="555111",
                            )
                            worker.request_fresh_board()
                        return res_r

                    worker._cli_runner = _runner_switching_mid_send
                    sends_before = len([x for x in mock_api.calls if x["method"] == "sendMessage"])
                    self.assertTrue(worker.run_outbound_step(ignore_debounce=True))

                    # Immediately after Pass 1 aborts, channel B's active_message_id MUST Still be None (NOT A's 102!),
                    # and Completion 2 MUST NOT have been sent to A!
                    st_mid = harness.store.get_or_init_telegram_bot_state("777040")
                    self.assertEqual(st_mid["chat_id"], "-100222")
                    self.assertIsNone(st_mid["active_message_id"])
                    self.assertTrue(worker._force_fresh_board.is_set())
                    pass1_sends = [x for x in mock_api.calls if x["method"] == "sendMessage"][sends_before:]
                    self.assertEqual(len(pass1_sends), 1)
                    self.assertEqual(pass1_sends[0]["fields"]["chat_id"], "-100111")
                    with harness.store._read_tx() as conn_chk:
                        a_row = conn_chk.execute(
                            "SELECT MAX(message_id) AS m FROM telegram_message_targets WHERE bot_id = '777040' AND chat_id = '-100111'"
                        ).fetchone()
                        assert a_row is not None and a_row["m"] is not None
                        a_sent_mid = int(a_row["m"])

                    # Pass 2 delivers Completion 2 strictly to channel B (-100222) and records B's own message_id!
                    self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                    st_after = harness.store.get_or_init_telegram_bot_state("777040")
                    self.assertEqual(st_after["chat_id"], "-100222")
                    self.assertIsNotNone(st_after["active_message_id"])
                    b_active_mid = int(st_after["active_message_id"])
                    if same_msg_id:
                        self.assertEqual(b_active_mid, a_sent_mid)
                    else:
                        self.assertNotEqual(b_active_mid, a_sent_mid)
                    self.assertFalse(worker._force_fresh_board.is_set())

                    all_after_sends = [x for x in mock_api.calls if x["method"] == "sendMessage"][sends_before:]
                    self.assertEqual([x["fields"]["chat_id"] for x in all_after_sends], ["-100111", "-100222"])
                    self.assertIn("Switch Completion 2", all_after_sends[1]["fields"]["text"])

                    # Subsequent live board edit MUST edit `-100222:b_active_mid` with B's header (Switch Completion 2, NOT Completion 1)!
                    c.update_project_progress(
                        live_p["project_id"],
                        actor="author",
                        expected_state_version=live_p["state_version"],
                        current_stage="Updated on channel B",
                    )
                    edits_before = len([x for x in mock_api.calls if x["method"] == "editMessageText"])
                    self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                    new_edits = [x for x in mock_api.calls if x["method"] == "editMessageText"][edits_before:]
                    self.assertEqual(len(new_edits), 1)
                    self.assertEqual(new_edits[0]["fields"]["chat_id"], "-100222")
                    self.assertEqual(int(new_edits[0]["fields"]["message_id"]), b_active_mid)
                    self.assertIn("Switch Completion 2", new_edits[0]["fields"]["text"])
                    self.assertNotIn("Switch Completion 1", new_edits[0]["fields"]["text"])
                finally:
                    mock_api.close()
                    harness.close()

    def test_open_question_restore_rechecks_live_turn_and_never_sends_next_turn_details_as_question(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            mock_api = _MockTelegramBotBackend(tmp)
            harness = SwappableServerHarness(tmp / "restore_race.db")
            try:
                c = harness.client()
                # Create question Turn #1 BEFORE bot is configured (`init_seq` will start past Turn #1).
                qp = c.create_project(
                    title="Pre-Bot Question Race",
                    goal="Never leak Turn 2 details as Turn 1 question.",
                    developer_client="Antigravity",
                    remaining_items=["S1"],
                    initial_turn={
                        "action": "ask_operator",
                        "summary_primary": "Вопрос хода №1?",
                        "summary_next": "1 или 2",
                        "options": ["Вариант А", "Вариант Б"],
                        "details": "TURN_1_QUESTION_CONTEXT",
                    },
                )
                pid_q = qp["project_id"]
                rid_q = qp["active_room"]["room_id"]

                conf_file = tmp / "telegram.conf"
                conf_file.write_text(
                    f'TELEGRAM_TOKEN="777041:SYNTHETIC_Q_RACE"\n'
                    f'TELEGRAM_CHAT="-100441"\n'
                    f'TELEGRAM_OWNER_ID="555441"\n'
                    f'{mock_api.extra_conf_lines()}',
                    encoding="utf-8",
                )
                worker = TelegramStatusWorker(
                    harness.store,
                    config_path=conf_file,
                    telegram_bin=mock_api.cli_bin,
                    base_url_provider=lambda: "http://review.example.test:8765",
                    min_edit_interval_sec=0.0,
                    poll_timeout_sec=0,
                )

                # Between `list_dashboard_snapshot` and `get_room(rid_q)`, operator answers Turn #1 and author sends normal review Turn #2!
                orig_get_room = harness.store.get_room
                raced = [False]

                def _raced_get_room(room_id: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
                    if not raced[0] and room_id == rid_q:
                        raced[0] = True
                        harness.store.add_operator_message(rid_q, {"text": "Ответ оператора на ход 1"})
                        c.send_turn(
                            rid_q,
                            actor="author",
                            expected_turn_seq=1,
                            action="review",
                            summary_primary="Обычное ревью хода №2",
                            summary_next="Проверка ревьюера",
                            details="SENTINEL_TURN_2_NORMAL_REVIEW_DETAILS",
                        )
                    return orig_get_room(room_id, *args, **kwargs)

                with patch.object(harness.store, "get_room", side_effect=_raced_get_room):
                    self.assertTrue(worker.run_outbound_step(ignore_debounce=True))

                sent_texts = [x["fields"]["text"] for x in mock_api.calls if x["method"] == "sendMessage"]
                self.assertEqual(len(sent_texts), 1)
                self.assertNotIn("🙋 <b>Нужен ответ", sent_texts[0])
                self.assertNotIn("SENTINEL_TURN_2_NORMAL_REVIEW_DETAILS", sent_texts[0])
                self.assertFalse(
                    harness.store.has_telegram_question_target("777041", "-100441", rid_q, 1, "author")
                )
                self.assertFalse(
                    harness.store.has_telegram_question_target("777041", "555441", rid_q, 1, "author")
                )
            finally:
                mock_api.close()
                harness.close()

    def test_dm_429_rate_limit_survives_incoming_start_while_403_clears_and_unready_fresh_board_sleeps(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            mock_api = _MockTelegramBotBackend(tmp)
            harness = SwappableServerHarness(tmp / "dm_429_spin.db")
            try:
                conf_file = tmp / "telegram.conf"
                conf_file.write_text(
                    f'TELEGRAM_TOKEN="777042:SYNTHETIC_DM_429"\n'
                    f'TELEGRAM_CHAT="-100442"\n'
                    f'TELEGRAM_OWNER_ID="555442"\n'
                    f'{mock_api.extra_conf_lines()}',
                    encoding="utf-8",
                )
                c = harness.client()
                worker = TelegramStatusWorker(
                    harness.store,
                    config_path=conf_file,
                    telegram_bin=mock_api.cli_bin,
                    base_url_provider=lambda: "http://review.example.test:8765",
                    min_edit_interval_sec=0.0,
                    poll_timeout_sec=0,
                )

                # 1) DM returns `429 retry_after=120`; incoming `/start` in DM MUST NOT clear the 120s rate-limit!
                mock_api.set_fail_send_chat("555442", 429, "Too Many Requests: retry after 120", retry_after=120)
                c.create_project(
                    title="DM 429 Rate Limit Project",
                    goal="Preserve 120s DM retry_after across /start.",
                    developer_client="Antigravity",
                    remaining_items=["S1"],
                    initial_turn={
                        "action": "ask_operator",
                        "summary_primary": "Вопрос при 429?",
                        "summary_next": "1 или 2",
                        "options": ["Да", "Нет"],
                    },
                )
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                self.assertEqual(worker._dm_backoff_reason_by_chat.get("555442"), "rate_limit")
                self.assertGreater(worker._dm_retry_after_by_chat.get("555442", 0.0), time.monotonic() + 100.0)

                mock_api.clear_fail_send_chat("555442")
                mock_api.push_updates(
                    [
                        {
                            "update_id": 1,
                            "message": {
                                "message_id": 10,
                                "from": {"id": 555442, "is_bot": False, "first_name": "Owner"},
                                "chat": {"id": 555442, "type": "private"},
                                "text": "/start",
                            },
                        }
                    ]
                )
                self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 1)
                self.assertTrue(worker._is_dm_backed_off("555442"))
                self.assertGreater(worker._dm_retry_after_by_chat.get("555442", 0.0), time.monotonic() + 100.0)
                dm_sends_before = len(
                    [x for x in mock_api.calls if x["method"] == "sendMessage" and x["fields"].get("chat_id") == "555442"]
                )
                worker.run_outbound_step(ignore_debounce=True)
                dm_sends_after = len(
                    [x for x in mock_api.calls if x["method"] == "sendMessage" and x["fields"].get("chat_id") == "555442"]
                )
                self.assertEqual(dm_sends_after, dm_sends_before)

                # 2) Before CLI binary exists, `request_fresh_board()` MUST sleep on Condition without busy-spinning,
                #    and deliver the preserved fresh board once CLI becomes ready!
                missing_bin = tmp / "not_installed_yet_telegram"
                unready_worker = TelegramStatusWorker(
                    harness.store,
                    config_path=conf_file,
                    telegram_bin=missing_bin,
                    base_url_provider=lambda: "http://review.example.test:8765",
                    refresh_interval_sec=2.0,
                    min_edit_interval_sec=0.0,
                    poll_timeout_sec=0,
                )
                step_calls = [0]
                orig_step = unready_worker.run_outbound_step

                def _counted_step(*args: Any, **kwargs: Any) -> bool:
                    step_calls[0] += 1
                    return orig_step(*args, **kwargs)

                unready_worker.run_outbound_step = _counted_step  # type: ignore[method-assign]
                unready_worker.request_fresh_board()
                th = threading.Thread(target=unready_worker._outbound_loop, daemon=True)
                th.start()
                try:
                    time.sleep(0.18)
                    self.assertLessEqual(step_calls[0], 3)
                    self.assertTrue(unready_worker._force_fresh_board.is_set())
                finally:
                    unready_worker.stop(timeout_sec=1.0)
                    th.join(timeout=1.0)
            finally:
                mock_api.close()
                harness.close()

    def test_reply_choice_preserves_mid_string_emoji_prefix_differences_and_blocks_blind_numeric_prompt(
        self,
    ) -> None:
        prefix = ("🟢🟡🔴 " * 11 + "А" * 230)[:230]
        options = [prefix + str(i) + "б" * 49 for i in range(1, 9)]
        hdr_html, _, _ = render_alert_header_html(
            alert_kind="ask_operator",
            base_url="http://review.example.test:8765",
            now_ts=1000.0,
            project=None,
            room={
                "room_id": "rm-mid-diff",
                "title": "З" * 110,
                "ball": "operator_dev",
                "turn_count": 3,
                "developer_client": "И" * 80,
            },
            turn={
                "seq": 3,
                "client_name": "И" * 80,
                "summary_primary": "В" * 240,
                "options": options,
                "recommendation": "Р" * 280,
                "details": "К" * 800,
            },
        )
        live_card, _ = compose_full_telegram_html(
            header_html=hdr_html,
            projects=[],
            rooms=[],
            base_url="http://review.example.test:8765",
            now_ts=1000.0,
        )
        final_card = compose_finalized_old_message_html(hdr_html)
        for card_html in (live_card, final_card):
            self.assertLessEqual(_telegram_visible_len(card_html), MAX_TELEGRAM_HTML_CHARS)
            self.assertIn("номером 1–8", card_html)
            m_bq = re.search(r"<blockquote expandable>(.*?)</blockquote>", card_html, flags=re.DOTALL)
            self.assertIsNotNone(m_bq)
            assert m_bq is not None
            unnumbered = [
                re.sub(r"^\d+\)\s*", "", ln).strip()
                for ln in m_bq.group(1).splitlines()
                if re.match(r"^\d+\)\s+", ln)
            ]
            self.assertEqual(len(unnumbered), 8)
            self.assertEqual(len(set(unnumbered)), 8)

        # If an extreme tiny budget forces un-numbered option strings to collide, numeric 1-8 prompt MUST be suppressed!
        from xreview.telegram_notify import _build_ask_header_within_budget

        tiny_hdr = _build_ask_header_within_budget(
            outer_lines=["🙋 <b>Вопрос</b>"],
            full_options=options,
            raw_details="",
            after_answer_hint="",
            max_visible_chars=40,
            numeric_reply_hint="↩️ <i>Ответь реплаем номером 1–8.</i>",
        )
        self.assertNotIn("номером 1–8", tiny_hdr)
        self.assertIn("ответь на это сообщение своим текстом", tiny_hdr)

    def test_relative_and_bare_telegram_bin_use_identical_executable_for_readiness_and_popen_and_superseded_opponent_timeout_skips(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cwd_dir = tmp / "cwd_dir"
            path_dir = tmp / "path_dir"
            cwd_dir.mkdir()
            path_dir.mkdir()
            cwd_script = cwd_dir / "telegram"
            path_script = path_dir / "telegram"
            cwd_script.write_text('#!/usr/bin/env bash\necho "msgid 4242 7"\n', encoding="utf-8")
            path_script.write_text('#!/usr/bin/env bash\necho "msgid 4242 55"\n', encoding="utf-8")
            cwd_script.chmod(0o755)
            path_script.chmod(0o755)

            conf_file = tmp / "tg.conf"
            conf_file.write_text('TELEGRAM_TOKEN="777043:SYNTHETIC_BIN"\nTELEGRAM_CHAT="4242"\n', encoding="utf-8")

            harness = SwappableServerHarness(tmp / "rel_bin.db", clock=lambda: 1000.0)
            try:
                old_cwd = os.getcwd()
                os.chdir(cwd_dir)
                try:
                    with patch.dict(os.environ, {"PATH": f"{path_dir}:{os.environ.get('PATH', '')}"}, clear=False):
                        w_rel = TelegramStatusWorker(
                            harness.store,
                            config_path=conf_file,
                            telegram_bin="./telegram",
                            base_url_provider=lambda: "http://review.example.test:8765",
                            min_edit_interval_sec=0.0,
                            poll_timeout_sec=0,
                        )
                        self.assertTrue(w_rel._is_cli_ready())
                        self.assertTrue(w_rel.run_outbound_step(ignore_debounce=True))
                        self.assertEqual(
                            harness.store.get_or_init_telegram_bot_state("777043")["active_message_id"],
                            7,
                        )

                        conf_bare = tmp / "tg_bare.conf"
                        conf_bare.write_text(
                            'TELEGRAM_TOKEN="777044:SYNTHETIC_BARE"\nTELEGRAM_CHAT="4242"\n',
                            encoding="utf-8",
                        )
                        w_bare = TelegramStatusWorker(
                            harness.store,
                            config_path=conf_bare,
                            telegram_bin="telegram",
                            base_url_provider=lambda: "http://review.example.test:8765",
                            min_edit_interval_sec=0.0,
                            poll_timeout_sec=0,
                        )
                        self.assertTrue(w_bare._is_cli_ready())
                        self.assertTrue(w_bare.run_outbound_step(ignore_debounce=True))
                        self.assertEqual(
                            harness.store.get_or_init_telegram_bot_state("777044")["active_message_id"],
                            55,
                        )
                finally:
                    os.chdir(old_cwd)

                # Also verify two `opponent_timeout` events on the same turn with `progress` between them:
                # only the active `timeout_message_id` is delivered!
                t_now = [50_000.0]
                (tmp / "tmo_dup").mkdir(exist_ok=True)
                mock_api = _MockTelegramBotBackend(tmp / "tmo_dup")
                h_tmo = SwappableServerHarness(
                    tmp / "tmo_dup" / "tmo.db",
                    clock=lambda: t_now[0],
                )
                try:
                    conf_t = tmp / "tmo_dup" / "tg.conf"
                    conf_t.write_text(
                        f'TELEGRAM_TOKEN="777045:SYNTHETIC_TMO"\n'
                        f'TELEGRAM_CHAT="4242"\n'
                        f'{mock_api.extra_conf_lines()}',
                        encoding="utf-8",
                    )
                    ct = h_tmo.client()
                    rt = ct.create_room(
                        title="Double Opponent Timeout Room",
                        developer_client="Antigravity",
                        initial_turn={"summary_primary": "T1", "summary_next": "Review"},
                    )
                    rid_t = rt["room_id"]
                    ct.join_room(rid_t, client_name="Codex", role="reviewer", claim=True)
                    wt = TelegramStatusWorker(
                        h_tmo.store,
                        config_path=conf_t,
                        telegram_bin=mock_api.cli_bin,
                        base_url_provider=lambda: "http://review.example.test:8765",
                        min_edit_interval_sec=0.0,
                        poll_timeout_sec=0,
                    )
                    self.assertTrue(wt.run_outbound_step(ignore_debounce=True))

                    # 1st 4h opponent_timeout on Turn #1 -> then reviewer calls `progress` -> 2nd 4h opponent_timeout on Turn #1!
                    t_now[0] = 65_000.0
                    self.assertEqual(len(h_tmo.store.check_expired_opponent_timeouts()), 1)
                    t_now[0] = 65_100.0
                    ct.update_progress(rid_t, actor="reviewer", expected_turn_seq=1, subtask="Resumed check")
                    t_now[0] = 80_000.0
                    self.assertEqual(len(h_tmo.store.check_expired_opponent_timeouts()), 1)

                    sends_b = len([x for x in mock_api.calls if x["method"] == "sendMessage"])
                    self.assertTrue(wt.run_outbound_step(ignore_debounce=True))
                    sends_a = len([x for x in mock_api.calls if x["method"] == "sendMessage"])
                    self.assertEqual(sends_a - sends_b, 1)
                finally:
                    mock_api.close()
                    h_tmo.close()
            finally:
                harness.close()


if __name__ == "__main__":
    unittest.main()
