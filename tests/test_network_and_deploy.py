"""Tests for read-auth, HttpOnly SSE auth cookie, room link content negotiation, and GitHub auto-deploy."""

from __future__ import annotations

from http.cookies import SimpleCookie
import json
from pathlib import Path
import tempfile
from typing import Any
import unittest

from ops.github_auto_deploy import DeployError, run_deploy_cycle
from tests.helpers import SwappableServerHarness, commit_files, run_git
from xreview.client import RemoteAPIError, ReviewClient, socketpair_http_transport
from xreview.server import HttpResponse, ReviewHTTPApp, SseStreamResponse
from xreview.store import ReviewStore


class NetworkAndDeployTest(unittest.TestCase):
    def test_health_endpoint_returns_version_without_auth_when_read_auth_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            store = ReviewStore(Path(tmp_str) / "xreview.db", admin_token="adm-tok")
            app = ReviewHTTPApp(store, require_read_auth=True, version="commit-abc123")
            client = ReviewClient(transport=socketpair_http_transport(lambda: app))
            health = client.health()
            self.assertEqual(health, {"status": "ok", "version": "commit-abc123"})

    def test_tokenless_default_allows_creating_joining_and_reading_rooms_without_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            try:
                anon = harness.client()
                room = anon.create_room(title="Zero-token room", developer_client="Antigravity")
                joined = anon.join_room(room["room_id"], client_name="Codex")
                self.assertEqual(joined["room"]["reviewer_client"], "Codex")
                turn = anon.send_turn(
                    room_id=room["room_id"],
                    actor="author",
                    expected_turn_seq=0,
                    summary_primary="Prepared findings.",
                    summary_next="Check conclusions.",
                )
                self.assertEqual(turn["room"]["ball"], "reviewer")
                self.assertEqual(len(anon.list_rooms()), 1)
            finally:
                harness.close()

    def test_require_read_auth_blocks_anonymous_and_accepts_httponly_cookie_for_api_and_sse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(
                Path(tmp_str) / "xreview.db",
                admin_token="adm-tok",
                require_write_auth=True,
                require_read_auth=True,
            )
            try:
                anon = harness.client()
                with self.assertRaises(RemoteAPIError) as err:
                    anon.list_rooms()
                self.assertEqual(err.exception.status, 401)

                bad_origin = harness.app.dispatch(
                    "POST",
                    "/api/auth",
                    headers={
                        "Host": "192.0.2.10:8765",
                        "Origin": "http://198.51.100.99:8765",
                        "Content-Type": "application/json",
                    },
                    body=b'{"token":"adm-tok"}',
                )
                assert isinstance(bad_origin, HttpResponse)
                self.assertEqual(bad_origin.status, 401)

                ok_login = harness.app.dispatch(
                    "POST",
                    "/api/auth",
                    headers={
                        "Host": "192.0.2.10:8765",
                        "Origin": "http://192.0.2.10:8765",
                        "Content-Type": "application/json",
                    },
                    body=b'{"token":"adm-tok"}',
                )
                assert isinstance(ok_login, HttpResponse)
                self.assertEqual(ok_login.status, 200)
                set_cookie = ok_login.headers["Set-Cookie"]
                self.assertIn("HttpOnly", set_cookie)
                self.assertIn("SameSite=Strict", set_cookie)

                jar = SimpleCookie()
                jar.load(set_cookie)
                cookie_val = jar["xreview_auth"].value
                self.assertNotEqual(cookie_val, "adm-tok")
                cookie_header = f"xreview_auth={cookie_val}"

                # Browser read-only cookie must never authorize write endpoints.
                write_with_cookie = harness.app.dispatch(
                    "POST",
                    "/api/rooms",
                    headers={
                        "Cookie": cookie_header,
                        "Content-Type": "application/json",
                    },
                    body=b'{"title":"Should fail","developer_client":"Browser"}',
                )
                assert isinstance(write_with_cookie, HttpResponse)
                self.assertEqual(write_with_cookie.status, 401)

                harness.client("adm-tok").create_room(
                    title="Protected room",
                    developer_client="Antigravity",
                    room_id="prot-1",
                )

                rooms_resp = harness.app.dispatch(
                    "GET",
                    "/api/rooms",
                    headers={"Cookie": cookie_header},
                )
                assert isinstance(rooms_resp, HttpResponse)
                self.assertEqual(rooms_resp.status, 200)
                self.assertEqual(len(json.loads(rooms_resp.body)["rooms"]), 1)

                sse_resp = harness.app.dispatch(
                    "GET",
                    "/api/events?max_events=1",
                    headers={"Cookie": cookie_header},
                )
                self.assertIsInstance(sse_resp, SseStreamResponse)
                assert isinstance(sse_resp, SseStreamResponse)
                joined_bytes = b"".join(sse_resp.chunks).decode("utf-8")
                self.assertIn("event: snapshot", joined_bytes)
                self.assertIn("prot-1", joined_bytes)
            finally:
                harness.close()

    def test_room_link_serves_dark_html_to_browser_and_json_when_accept_is_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            harness.client(harness.admin_token).create_room(
                title="Link negotiation",
                developer_client="Antigravity",
                room_id="lnk-1",
            )

            html_resp = harness.app.dispatch(
                "GET",
                "/r/lnk-1",
                headers={"Accept": "text/html,application/xhtml+xml"},
            )
            assert isinstance(html_resp, HttpResponse)
            self.assertEqual(html_resp.status, 200)
            self.assertIn("text/html", html_resp.headers["Content-Type"])
            self.assertIn(b"xreview-hint", html_resp.body)

            json_resp = harness.app.dispatch(
                "GET",
                "/r/lnk-1",
                headers={"Accept": "application/json"},
            )
            assert isinstance(json_resp, HttpResponse)
            self.assertEqual(json_resp.status, 200)
            self.assertEqual(json.loads(json_resp.body)["room"]["room_id"], "lnk-1")

    def test_github_auto_deploy_waits_for_green_ci_before_activating_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream = tmp / "upstream"
            upstream.mkdir()
            run_git(upstream, "init", "-b", "main")
            run_git(upstream, "config", "user.name", "Builder")
            run_git(upstream, "config", "user.email", "builder@example.local")

            sha_v1 = commit_files(
                upstream,
                {
                    "tests/__init__.py": "",
                    "tests/test_ok.py": (
                        "import unittest\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_ok(self):\n"
                        "        self.assertTrue(True)\n"
                    ),
                    "app.txt": "v1\n",
                },
                "Release v1",
            )

            app_root = tmp / "opt-cross-review"
            live_version: dict[str, str | None] = {"v": None}
            ci_conclusion: dict[str, str] = {"state": "pending"}

            def _fake_github(url: str, token: str | None) -> dict[str, Any]:
                if "/check-runs" in url:
                    if ci_conclusion["state"] == "pending":
                        return {"check_runs": [{"name": "tests", "status": "in_progress", "conclusion": None}]}
                    return {
                        "check_runs": [
                            {"name": "tests", "status": "completed", "conclusion": ci_conclusion["state"]}
                        ]
                    }
                raise AssertionError(f"unexpected REST API URL {url}")

            def _fake_restart(service_name: str) -> None:
                live_version["v"] = (app_root / "current" / "BUILD_COMMIT").read_text(encoding="utf-8").strip()

            res_pending = run_deploy_cycle(
                app_root=app_root,
                github_repo="owner/cross-review",
                clone_url=str(upstream),
                github_fetcher=_fake_github,
                health_fetcher=lambda _: live_version["v"],
                service_restarter=_fake_restart,
            )
            self.assertEqual(res_pending.outcome, "ci_pending")
            self.assertFalse((app_root / "current").exists())

            ci_conclusion["state"] = "success"
            res_deployed = run_deploy_cycle(
                app_root=app_root,
                github_repo="owner/cross-review",
                clone_url=str(upstream),
                github_fetcher=_fake_github,
                health_fetcher=lambda _: live_version["v"],
                service_restarter=_fake_restart,
            )
            self.assertEqual(res_deployed.outcome, "deployed")
            self.assertEqual(live_version["v"], sha_v1)

    def test_github_auto_deploy_rolls_back_to_previous_release_and_records_failed_sha_on_bad_health(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream = tmp / "upstream"
            upstream.mkdir()
            run_git(upstream, "init", "-b", "main")
            run_git(upstream, "config", "user.name", "Builder")
            run_git(upstream, "config", "user.email", "builder@example.local")

            sha_v1 = commit_files(
                upstream,
                {
                    "tests/__init__.py": "",
                    "tests/test_ok.py": (
                        "import unittest\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_ok(self):\n"
                        "        self.assertTrue(True)\n"
                    ),
                    "app.txt": "v1\n",
                },
                "Release v1",
            )

            app_root = tmp / "opt-cross-review"
            live_version: dict[str, str | None] = {"v": None}

            def _fake_github(url: str, token: str | None) -> dict[str, Any]:
                if "/check-runs" in url:
                    return {
                        "check_runs": [
                            {"name": "tests", "status": "completed", "conclusion": "success"}
                        ]
                    }
                raise AssertionError(f"unexpected REST API URL {url}")

            def _restart_v1_works_v2_breaks(service_name: str) -> None:
                curr_sha = (app_root / "current" / "BUILD_COMMIT").read_text(encoding="utf-8").strip()
                live_version["v"] = sha_v1 if curr_sha == sha_v1 else None

            res_v1 = run_deploy_cycle(
                app_root=app_root,
                github_repo="owner/cross-review",
                clone_url=str(upstream),
                github_fetcher=_fake_github,
                health_fetcher=lambda _: live_version["v"],
                service_restarter=_restart_v1_works_v2_breaks,
            )
            self.assertEqual(res_v1.outcome, "deployed")

            sha_v2 = commit_files(upstream, {"app.txt": "v2\n"}, "Release v2")

            with self.assertRaises(DeployError):
                run_deploy_cycle(
                    app_root=app_root,
                    github_repo="owner/cross-review",
                    clone_url=str(upstream),
                    health_timeout_sec=0.3,
                    health_poll_interval_sec=0.05,
                    github_fetcher=_fake_github,
                    health_fetcher=lambda _: live_version["v"],
                    service_restarter=_restart_v1_works_v2_breaks,
                )

            self.assertEqual(live_version["v"], sha_v1)
            self.assertEqual(
                (app_root / "current" / "BUILD_COMMIT").read_text(encoding="utf-8").strip(),
                sha_v1,
            )
            self.assertEqual(
                (app_root / "failed-sha").read_text(encoding="utf-8").strip(),
                sha_v2,
            )

            res_skip = run_deploy_cycle(
                app_root=app_root,
                github_repo="owner/cross-review",
                clone_url=str(upstream),
                github_fetcher=_fake_github,
                health_fetcher=lambda _: live_version["v"],
                service_restarter=_restart_v1_works_v2_breaks,
            )
            self.assertEqual(res_skip.outcome, "skipped_failed_sha")

    def test_oversized_content_length_413_response_includes_xreview_version_header(self) -> None:
        expected_sha = "b" * 40
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "413.db", version=expected_sha)
            try:
                captured_headers: list[Any] = []
                transport = socketpair_http_transport(
                    lambda: harness.app,
                    on_response_headers=captured_headers.append,
                )
                status, raw = transport(
                    "POST",
                    "/api/rooms",
                    {"Content-Type": "application/json", "Content-Length": "999999999"},
                    None,
                    5.0,
                )
                self.assertEqual(status, 413)
                self.assertEqual(json.loads(raw)["code"], "payload_too_large")
                self.assertEqual(len(captured_headers), 1)
                self.assertEqual(captured_headers[0].get("X-XReview-Version"), expected_sha)
                self.assertTrue(captured_headers[0].get("X-XReview-Skill-Hash"))
                self.assertIn("goal_spec", captured_headers[0].get("X-XReview-Capabilities") or "")
            finally:
                harness.close()

    def test_server_exposes_skill_markdown_and_bundle_api_with_skill_hash_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "skill_srv.db", version="c" * 40)
            try:
                client = harness.client()
                meta = client.get_skill_bundle(include_files=False)
                self.assertEqual(meta["version"], "c" * 40)
                self.assertEqual(meta["skill_hash"], client.last_server_skill_hash)
                self.assertNotIn("contents", meta)
                self.assertIn("SKILL.md", meta["files"])
                self.assertIn("SKILL.ru.md", meta["files"])
                self.assertIn("bin/xreview", meta["executable"])

                full = client.get_skill_bundle(include_files=True)
                self.assertEqual(full["skill_hash"], meta["skill_hash"])
                self.assertIn("name: cross-review", full["contents"]["SKILL.md"])
                self.assertIn("name: cross-review", full["contents"]["SKILL.ru.md"])

                md_en = harness.app.dispatch("GET", "/SKILL.md", headers={})
                assert isinstance(md_en, HttpResponse)
                self.assertEqual(md_en.status, 200)
                self.assertIn("text/markdown", md_en.headers["Content-Type"])
                self.assertEqual(md_en.headers["X-XReview-Skill-Hash"], meta["skill_hash"])
                self.assertIn("name: cross-review", md_en.body.decode("utf-8"))

                md_ru = harness.app.dispatch("GET", "/SKILL.ru.md", headers={})
                assert isinstance(md_ru, HttpResponse)
                self.assertEqual(md_ru.status, 200)
                self.assertIn("Гарантия качества", md_ru.body.decode("utf-8"))
            finally:
                harness.close()


if __name__ == "__main__":
    unittest.main()
