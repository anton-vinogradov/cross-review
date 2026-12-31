"""Tests for honest activity states, operator pause wakeup, Telegram live status board, and CLI sync."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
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
from xreview.telegram_notify import (
    MAX_TELEGRAM_HTML_CHARS,
    TelegramStatusWorker,
    compose_full_telegram_html,
    render_alert_header_html,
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
            "fail_next_send": None,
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

    def set_fail_edit(self, message_id: int, status_code: int, description: str) -> None:
        def _set(d: dict[str, Any]) -> None:
            d["fail_edit_message_ids"][str(int(message_id))] = [int(status_code), str(description)]

        self._mutate(_set)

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
                offset_raw = (fields.get("offset") or "0").strip()
                offset = int(offset_raw) if offset_raw.lstrip("-").isdigit() else 0
                visible = [u for u in d["updates"] if int(u["update_id"]) >= offset]
                d["updates"] = visible
                return 200, {"ok": True, "result": list(visible)}
            if api_method == "sendMessage":
                if d.get("fail_next_send"):
                    code, desc = d["fail_next_send"]
                    d["fail_next_send"] = None
                    return int(code), {"ok": False, "error_code": int(code), "description": desc}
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
                    code, desc = d["fail_edit_message_ids"][mid_str]
                    return int(code), {"ok": False, "error_code": int(code), "description": desc}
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
            if api_method == "setMyProfilePhoto":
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
                    off_s = (fields.get("offset") or "0").strip()
                    off = int(off_s) if off_s.lstrip("-").isdigit() else 0
                    vis = [u for u in d["updates"] if int(u["update_id"]) >= off]
                    d["updates"] = vis
                    resp = {{"ok": True, "result": list(vis)}}
                elif api_method == "sendMessage":
                    if d.get("fail_next_send"):
                        c0, desc0 = d["fail_next_send"]
                        d["fail_next_send"] = None
                        code, resp = int(c0), {{"ok": False, "error_code": int(c0), "description": desc0}}
                    else:
                        d["next_message_id"] = int(d["next_message_id"]) + 1
                        mid = int(d["next_message_id"])
                        resp = {{"ok": True, "result": {{"message_id": mid, "chat": {{"id": fields.get("chat_id", "")}}, "text": fields.get("text", "")}}}}
                elif api_method == "editMessageText":
                    ms = str(int(fields.get("message_id") or "0"))
                    if ms in d["fail_edit_message_ids"]:
                        c0, desc0 = d["fail_edit_message_ids"][ms]
                        code, resp = int(c0), {{"ok": False, "error_code": int(c0), "description": desc0}}
                    else:
                        resp = {{"ok": True, "result": {{"message_id": int(ms), "chat": {{"id": fields.get("chat_id", "")}}, "text": fields.get("text", "")}}}}
                elif api_method == "setChatPhoto" and d.get("fail_chat_photo"):
                    code, resp = 400, {{"ok": False, "error_code": 400, "description": "Bad Request: not enough rights"}}
                STATE_FILE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
                return code, resp

        if updates_mode:
            f = {{}}
            if updates_offset:
                f["offset"] = updates_offset
            if updates_timeout:
                f["timeout"] = updates_timeout
            code, data = call_api("getUpdates", f)
            if not data.get("ok"):
                sys.stderr.write(f"getUpdates failed: {{data.get('description')}}\\n")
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
        if edit_target:
            cid, mid = edit_target.rsplit(":", 1)
            f = {{"chat_id": cid, "message_id": mid, "text": text}}
            if parse_mode:
                f["parse_mode"] = parse_mode
            code, data = call_api("editMessageText", f)
            if not data.get("ok"):
                desc = str(data.get("description") or "")
                if code == 400 and "message is not modified" in desc.lower():
                    if print_id:
                        print(f"msgid {{cid}} {{mid}}")
                    sys.exit(0)
                sys.stderr.write(f"edit failed ({{code}}): {{desc}}\\n")
                sys.exit(1)
            if print_id:
                print(f"msgid {{cid}} {{data['result']['message_id']}}")
            sys.exit(0)

        if not chats:
            sys.stderr.write("no chat\\n")
            sys.exit(1)
        cid = chats[0]
        f = {{"chat_id": cid, "text": text}}
        if parse_mode:
            f["parse_mode"] = parse_mode
        if disable_notif:
            f["disable_notification"] = "true"
        code, data = call_api("sendMessage", f)
        if not data.get("ok"):
            sys.stderr.write(f"send failed ({{code}}): {{data.get('description')}}\\n")
            sys.exit(1)
        if print_id:
            print(f"msgid {{cid}} {{data['result']['message_id']}}")
        sys.exit(0)
        """
    )
    stub_path.write_text(stub_code, encoding="utf-8")
    stub_path.chmod(0o755)
    return stub_path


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

                # Queue initial private /start from owner user_id=555111.
                mock_api.push_updates(
                    [
                        {
                            "update_id": 10,
                            "message": {
                                "message_id": 1,
                                "from": {"id": 555111, "is_bot": False, "first_name": "Owner"},
                                "chat": {"id": 555111, "type": "private"},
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
                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))

                state1 = harness.store.get_or_init_telegram_bot_state("777001")
                self.assertEqual(state1["chat_id"], "555111")
                self.assertTrue(state1["chat_locked"])
                self.assertEqual(state1["next_update_id"], 11)
                methods_phase1 = [c["method"] for c in mock_api.calls]
                self.assertIn("setMyProfilePhoto", methods_phase1)
                self.assertNotIn("setChatPhoto", methods_phase1)
                self.assertIn("sendMessage", methods_phase1)

                # Stranger trying to add bot to another channel is ignored; locked owner adding bot to channel migrates!
                mock_api.push_updates(
                    [
                        {
                            "update_id": 11,
                            "my_chat_member": {
                                "from": {"id": 999999, "is_bot": False},
                                "chat": {"id": -100888999, "type": "channel"},
                                "new_chat_member": {"status": "administrator"},
                            },
                        },
                        {
                            "update_id": 12,
                            "my_chat_member": {
                                "from": {"id": 555111, "is_bot": False},
                                "chat": {"id": -100555777, "type": "channel"},
                                "new_chat_member": {"status": "administrator"},
                            },
                        },
                    ]
                )
                self.assertEqual(worker.run_inbound_step(poll_timeout_override=0), 2)
                state2 = harness.store.get_or_init_telegram_bot_state("777001")
                self.assertEqual(state2["chat_id"], "-100555777")
                self.assertIsNone(state2["active_message_id"])

                self.assertTrue(worker.run_outbound_step(ignore_debounce=True))
                chat_photo_calls = [c for c in mock_api.calls if c["method"] == "setChatPhoto"]
                self.assertEqual(len(chat_photo_calls), 1)
                self.assertEqual(chat_photo_calls[0]["fields"]["chat_id"], "-100555777")
                chan_sends = [
                    c
                    for c in mock_api.calls
                    if c["method"] == "sendMessage" and c["fields"].get("chat_id") == "-100555777"
                ]
                self.assertEqual(len(chan_sends), 1)
            finally:
                mock_api.close()
                harness.close()

    def test_telegram_worker_edits_live_board_recovers_deleted_message_and_preserves_new_board_on_old_footer_failure(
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
                self.assertLessEqual(len(composed_big), MAX_TELEGRAM_HTML_CHARS)
                self.assertLessEqual(len(composed_big), 4096)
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
                self.assertIn("<blockquote expandable>", sent_html)
                self.assertIn("9100 (отдельный сокет)", sent_html)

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
                                "chat": {"id": 999000, "type": "private"},
                                "reply_to_message": {"message_id": author_q_mid},
                                "text": "2",
                            },
                        },
                        {
                            "update_id": 501,
                            "message": {
                                "message_id": 11,
                                "chat": {"id": 555222, "type": "private"},
                                "text": "2",
                            },
                        },
                        {
                            "update_id": 502,
                            "message": {
                                "message_id": 12,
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
                                "chat": {"id": 555222, "type": "private"},
                                "reply_to_message": {"message_id": author_q_mid},
                                "text": "2",
                            },
                        },
                        {
                            "update_id": 504,
                            "message": {
                                "message_id": 14,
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
                target_bin=target_bin,
            )
            self.assertEqual(installed_sha, tg_sha1)
            self.assertTrue(os.access(target_bin, os.X_OK))
            out_v1 = subprocess.check_output([str(target_bin)], text=True).strip()
            self.assertEqual(out_v1, "telegram-cli-v1")

            # Advance telegram.sh upstream to v2 and verify `run_deploy_cycle(..., sync_telegram_cli=True)`
            # updates `target_bin` EVEN when cross-review itself is already `up_to_date`!
            tg_sha2 = commit_files(
                tg_src,
                {"telegram": '#!/usr/bin/env bash\necho "telegram-cli-v2"\n'},
                "Update telegram.sh v2",
            )
            run_git(tg_src, "push", str(tg_bare), "master:master")

            fake_xr_sha = "a" * 40
            (app_root / "releases" / fake_xr_sha).mkdir(parents=True)
            (app_root / "releases" / fake_xr_sha / "BUILD_COMMIT").write_text(
                fake_xr_sha + "\n", encoding="utf-8"
            )
            (app_root / "current").symlink_to(app_root / "releases" / fake_xr_sha)

            res = run_deploy_cycle(
                app_root=app_root,
                github_repo="example/cross-review",
                clone_url="https://example.test/cross-review.git",
                ref_resolver=lambda url, br: tg_sha2 if url == str(tg_bare) else fake_xr_sha,
                health_fetcher=lambda _u: fake_xr_sha,
                sync_telegram_cli=True,
                telegram_cli_clone_url=str(tg_bare),
                telegram_cli_branch="master",
                telegram_cli_bin=target_bin,
                telegram_conf_path=conf_path,
            )
            self.assertEqual(res.outcome, "up_to_date")
            out_v2 = subprocess.check_output([str(target_bin)], text=True).strip()
            self.assertEqual(out_v2, "telegram-cli-v2")


if __name__ == "__main__":
    unittest.main()
