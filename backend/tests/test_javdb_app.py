import asyncio
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import javdb_app
from scrapers import javdb


MOVIE = {
    "id": "Example1",
    "number": "TEST-001",
    "title": "Example",
    "thumb_url": "https://c0.jdbstatic.com/thumbs/aa/Example1.jpg",
    "release_date": "2026-10-01",
    "updated_at": "2026-11-05T10:30:00Z",
}
SESSION = javdb_app.Session("https://api.example.test", "test-device", "test-token")


class JavdbAppTests(unittest.TestCase):
    @patch("javdb_app.load_session", return_value=None)
    @patch("javdb_app._request")
    def test_missing_session_calls_no_upstream(self, request, _session):
        self.assertEqual(javdb_app.check_app_api(), {"status": "login_required", "logged_in": False})
        self.assertEqual(javdb_app.fetch_latest(40), [])
        request.assert_not_called()

    @patch("javdb_app.load_session", return_value=SESSION)
    @patch("javdb_app.subprocess.run", return_value=subprocess.CompletedProcess(
        args=[], returncode=1, stdout=b'{"error":"private diagnostic"}',
    ))
    def test_rejected_session_does_not_fetch_or_report_errors(self, run, _session):
        self.assertEqual(javdb_app.check_app_api(), {"status": "auth_unavailable", "logged_in": False})
        self.assertEqual(run.call_count, 1)

    @patch("javdb_app.load_session", return_value=SESSION)
    @patch("javdb_app.subprocess.run")
    def test_success_reports_only_status_count_and_time_for_both_zones(self, run, _session):
        def reply(argv, **kwargs):
            payload = json.loads(kwargs["input"])
            response = {"status": "ok"} if payload["operation"] == "check" else {
                "movies": [{"title": "private title"}] if payload["zone"] == "censored" else [],
            }
            return subprocess.CompletedProcess(argv, 0, json.dumps(response).encode())
        run.side_effect = reply
        result = javdb_app.check_app_api()
        self.assertEqual(set(result), {"status", "logged_in", "zones"})
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["zones"]["censored"]["count"], 1)
        self.assertEqual(result["zones"]["uncensored"]["count"], 0)
        self.assertNotIn("private title", json.dumps(result))

    @patch("javdb_app._browse_recent")
    @patch("javdb_app.load_session", return_value=SESSION)
    def test_latest_paginates_and_deduplicates_by_id(self, _session, browse):
        second = {**MOVIE, "id": "Example2", "number": "TEST-002"}
        browse.side_effect = [{"movies": [MOVIE]}, {"movies": [MOVIE, second]}]
        self.assertEqual(javdb_app.fetch_latest(2), [MOVIE, second])
        self.assertEqual([call.args[1:3] for call in browse.call_args_list], [(1, 2), (2, 2)])

    @patch("javdb_app._request")
    @patch("javdb_app.load_session", return_value=SESSION)
    def test_search_labels_only_unambiguous_zone_membership(self, _session, request):
        second = {**MOVIE, "id": "Example2", "number": "TEST-002"}
        request.side_effect = [
            {"movies": [dict(MOVIE), dict(second)]},
            {"movies": [MOVIE, second]},
            {"movies": [second]},
        ]
        rows = javdb_app.fetch_search("Example", 2)
        self.assertEqual(rows[0]["_verified_zone"], "censored")
        self.assertNotIn("_verified_zone", rows[1])
        self.assertEqual(request.call_args_list[-1].kwargs["query"], "Example")

    @patch("javdb_app.subprocess.run")
    def test_login_passes_password_only_on_stdin_and_persists_token(self, run):
        password = " 密碼+&=%#?! "

        def reply(argv, **kwargs):
            payload = json.loads(kwargs["input"])
            if payload["operation"] == "login":
                self.assertEqual(payload["username"], "user@example.test")
                self.assertEqual(payload["password"], password)
                data = {"status": "ok", "host": SESSION.host, "token": SESSION.token}
            else:
                self.assertEqual(payload["token"], SESSION.token)
                self.assertNotIn("password", payload)
                self.assertNotIn("username", payload)
                data = {"status": "ok", "movies": []}
            self.assertEqual(len(argv), 1)
            return subprocess.CompletedProcess(argv, 0, json.dumps(data).encode())
        run.side_effect = reply
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "javdb-app-session.json"
            with patch.object(javdb_app, "_session_path", return_value=path):
                result = javdb_app.login_and_test(" user@example.test ", password)
                self.assertTrue(result["logged_in"])
                self.assertNotIn(SESSION.token, json.dumps(result))
                self.assertEqual(set(json.loads(path.read_text())), {"host", "device_id", "token", "username"})
                self.assertEqual(javdb_app.load_session().username, "user@example.test")
                if os.name != "nt":
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(javdb_app.load_session().token, SESSION.token)
                self.assertFalse(javdb_app.clear_session()["logged_in"])
                self.assertFalse(path.exists())

    @patch("javdb_app._request", return_value={"status": "login_rejected", "error": "private upstream text"})
    def test_failed_login_keeps_the_current_session(self, _request):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "javdb-app-session.json"
            with patch.object(javdb_app, "_session_path", return_value=path):
                javdb_app._save_session(SESSION)
                self.assertEqual(javdb_app.login_and_test("example", "password"),
                                 {"status": "login_rejected", "logged_in": False})
                self.assertEqual(javdb_app.load_session(), SESSION)

    @patch("javdb_app.load_session", return_value=SESSION)
    @patch("javdb_app._request", return_value={"status": "route_ok", "host": "api.example.test", "elapsed_ms": 12})
    def test_network_probe_sends_no_saved_credentials(self, request, _session):
        self.assertEqual(javdb_app.probe_app_api(),
                         {"status": "route_ok", "host": "api.example.test", "elapsed_ms": 12})
        request.assert_called_once_with("probe", timeout=8, device_id=SESSION.device_id, host=SESSION.host)

    @patch("javdb_app.load_session", return_value=None)
    @patch("javdb_app._request")
    def test_login_preserves_failure_stage_without_echoing_raw_error(self, request, _session):
        for status in ("route_unavailable", "login_timeout", "login_rejected", "login_transport_error"):
            with self.subTest(status=status):
                request.return_value = {"status": status, "error": "private"}
                self.assertEqual(javdb_app.login_and_test("example", "password"),
                                 {"status": status, "logged_in": False})
        request.return_value = {"status": "login_http_error", "http_status": 403, "error": "private"}
        self.assertEqual(javdb_app.login_and_test("example", "password"),
                         {"status": "login_http_error", "http_status": 403, "logged_in": False})


class JavdbAppRoutingTests(unittest.IsolatedAsyncioTestCase):
    @patch.object(javdb, "app_enabled", return_value=False)
    @patch.object(javdb_app, "fetch_latest")
    @patch.object(javdb, "_fetch_list_only", new_callable=AsyncMock)
    async def test_latest_uses_web_when_disabled(self, web, fetch, _enabled):
        web.return_value = [{"code": MOVIE["number"]}]
        rows = await javdb.get_latest(max_results=1)
        self.assertEqual(rows[0]["javdb_zone"], "censored")
        fetch.assert_not_called()

    @patch.object(javdb, "app_enabled", return_value=True)
    @patch.object(javdb_app, "fetch_latest", return_value=[MOVIE])
    @patch.object(javdb, "_fetch_list_only", new_callable=AsyncMock)
    async def test_latest_prefers_app_and_uses_web_for_short_result(self, web, _fetch, _enabled):
        rows = await javdb.get_latest(max_results=1)
        self.assertEqual(rows[0]["javdb_zone"], "censored")
        self.assertEqual(rows[0]["javdb_updated_at"], "2026-11-05")
        web.assert_not_awaited()
        web.return_value = [{"code": "WEB-001"}, {"code": "WEB-002"}]
        self.assertEqual(len(await javdb.get_latest(max_results=2)), 2)
        web.assert_awaited_once()

    @patch.object(javdb, "_runtime_options", return_value={"latest_mixed": True, "app_api_enabled": True})
    @patch.object(javdb_app, "fetch_latest")
    @patch.object(javdb, "_fetch_list_only", new_callable=AsyncMock)
    async def test_latest_mixes_zones_and_falls_back_to_the_matching_web_page(self, web, fetch, _options):
        fetch.side_effect = lambda _limit, *, zone: [
            MOVIE, {**MOVIE, "id": "Example2", "number": "TEST-002"},
        ] if zone == "censored" else []
        web.return_value = [{"code": "UNC-001", "url": "https://javdb.com/v/Unc1"}]
        rows = await javdb.get_latest(max_results=2)
        self.assertEqual([row["javdb_zone"] for row in rows], ["censored", "uncensored"])
        self.assertEqual([row["code"] for row in rows], ["TEST-001", "UNC-001"])
        self.assertEqual({call.kwargs["zone"] for call in fetch.call_args_list},
                         {"censored", "uncensored"})
        web.assert_awaited_once()
        self.assertIn("/uncensored?", web.await_args.args[0](1))

    @patch.object(javdb, "_runtime_options", return_value={"latest_mixed": True})
    @patch.object(javdb, "_latest_for_zone", new_callable=AsyncMock)
    async def test_latest_keeps_both_zones_and_deduplicates_before_sorting(self, fetch, _options):
        async def zone_rows(zone, *_args):
            if zone == "censored":
                return [{"code": "ABC-001", "javdb_updated_at": "2026-12-01"},
                        {"code": "ABC-002", "javdb_updated_at": "2026-12-02"},
                        {"code": "ABC-003", "javdb_updated_at": "2026-12-03"}]
            return [{"code": "ABC001", "javdb_updated_at": "2026-12-01"},
                    {"code": "UNC-001", "javdb_updated_at": "2026-11-10"}]
        fetch.side_effect = zone_rows
        rows = await javdb.get_latest(max_results=3)
        self.assertEqual([row["code"] for row in rows], ["ABC-002", "ABC-001", "UNC-001"])

    @patch.object(javdb, "_runtime_options", return_value={"latest_mixed": True})
    @patch.object(javdb, "_latest_for_zone", new_callable=AsyncMock)
    async def test_latest_retains_one_zone_when_the_other_raises(self, fetch, _options):
        fetch.side_effect = [[{"code": "ABC-001"}, {"code": "ABC-002"}], OSError("test only")]
        self.assertEqual(await javdb.get_latest(max_results=2), [{"code": "ABC-001"}, {"code": "ABC-002"}])

    @patch.object(javdb, "_runtime_options", return_value={"latest_mixed": True})
    @patch.object(javdb, "_MIXED_ZONE_TIMEOUT", 0.01)
    @patch.object(javdb, "_latest_for_zone", new_callable=AsyncMock)
    async def test_latest_retains_fast_zone_when_other_zone_times_out(self, fetch, _options):
        async def zone_rows(zone, *_args):
            if zone == "uncensored":
                await asyncio.Event().wait()
            return [{"code": "ABC-001"}]
        fetch.side_effect = zone_rows
        self.assertEqual(await javdb.get_latest(max_results=2), [{"code": "ABC-001"}])

    @patch.object(javdb_app, "fetch_detail")
    async def test_detail_maps_actors_samples_synopsis_and_magnets(self, fetch):
        image = "https://c0.jdbstatic.com/preview/Example1.jpg"
        fetch.return_value = {
            **MOVIE, "movie_type": 1, "actors": [{"name": "Example Actor", "avatar_url": image}],
            "tags": [{"name": "Example Tag"}], "synopsis": "Example overview",
            "preview_images": [{"large_url": image}], "has_preview_images": True,
            "magnets": [{"hash": "a" * 40, "name": "Example", "cnsub": True}],
        }
        row = await javdb.fetch_app_detail("https://javdb.com/v/Example1", SESSION)
        self.assertEqual(row["javdb_zone"], "uncensored")
        self.assertEqual(row["actors"], [{"name": "Example Actor", "avatar": image}])
        self.assertEqual(row["samples"], [image])
        self.assertEqual(row["description"], "Example overview")
        self.assertTrue(row["magnets"][0]["subtitle"])
        fetch.return_value["preview_images"] = []
        self.assertIsNone(await javdb.fetch_app_detail("https://javdb.com/v/Example1", SESSION))
