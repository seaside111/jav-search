import asyncio
import json
import os
from pathlib import Path
import subprocess
import tempfile
from time import monotonic
import unittest
from unittest.mock import AsyncMock, patch

import javdb_app
from scrapers import _merge_lists, enrich, fc2, javdb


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
    def issue_challenge(self, seconds=60):
        challenge_id = "a" * 32
        with javdb_app._challenges_lock:
            javdb_app._challenges[challenge_id] = javdb_app.LoginChallenge(
                "upstream-key", SESSION.device_id, monotonic() + seconds,
            )
        self.addCleanup(javdb_app._challenges.pop, challenge_id, None)
        return challenge_id

    @patch("javdb_app.load_session", return_value=SESSION)
    @patch("javdb_app._request")
    def test_captcha_hides_upstream_key_and_rejects_reuse(self, request, _session):
        request.side_effect = [
            {"status": "ok", "captcha_key": "upstream-key", "image": "encoded-gif", "expires_in": 300},
            {"status": "captcha_invalid"},
        ]
        challenge = javdb_app.request_login_challenge()
        request.assert_called_once_with("captcha", timeout=10, device_id=SESSION.device_id)
        self.assertEqual(challenge["status"], "captcha_ready")
        self.assertNotIn("upstream-key", json.dumps(challenge))
        args = ("example", "password", challenge["challenge_id"], "code")
        self.assertEqual(javdb_app.login_and_test(*args)["status"], "captcha_invalid")
        self.assertEqual(request.call_args.kwargs["device_id"], SESSION.device_id)
        self.assertEqual(javdb_app.login_and_test(*args)["status"], "captcha_expired")
        self.assertEqual(request.call_count, 2)

    @patch("javdb_app._request")
    def test_first_login_keeps_challenge_uuid_and_does_not_send_device_secret(self, request):
        with tempfile.TemporaryDirectory() as root:
            session_path = Path(root) / "javdb-app-session.json"
            device_path = session_path.with_name("javdb-app-device.json")
            device_path.write_text('{"device_id":"registered","device_secret":"private"}', encoding="utf-8")
            with patch.object(javdb_app, "_session_path", return_value=session_path):
                request.side_effect = [
                    {"status": "ok", "captcha_key": "key", "image": "image", "expires_in": 300},
                    {"status": "ok", "host": SESSION.host, "token": SESSION.token},
                    *[{"status": "ok", "movies": []} for _ in javdb_app.TEST_ZONES],
                ]
                challenge = javdb_app.request_login_challenge()
                uuid = request.call_args.kwargs["device_id"]
                self.assertTrue(uuid)
                result = javdb_app.login_and_test("user", "password", challenge["challenge_id"], "code")
                self.assertEqual(result["status"], "ready")
                self.assertEqual(request.call_args_list[1].kwargs["device_id"], uuid)
                self.assertEqual(javdb_app.load_session().device_id, uuid)
                self.assertNotIn("private", session_path.read_text() + json.dumps([result, challenge]))
                self.assertNotIn("password", session_path.read_text())
                javdb_app.clear_session()
                self.assertTrue(device_path.is_file())
                self.assertFalse(session_path.exists())

    @patch("javdb_app._request")
    def test_missing_and_expired_challenges_do_not_submit_password(self, request):
        self.assertEqual(javdb_app.login_and_test("example", "password")["status"], "captcha_required")
        self.assertEqual(javdb_app.login_and_test(
            "example", "password", self.issue_challenge(-1), "code",
        )["status"], "captcha_expired")
        request.assert_not_called()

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

    @patch("javdb_app._browse_recent", side_effect=[{"movies": [MOVIE]}, {"status": "request_failed"}])
    @patch("javdb_app.load_session", return_value=SESSION)
    def test_latest_keeps_successful_pages_when_next_page_fails(self, _session, _browse):
        self.assertEqual(javdb_app.fetch_latest(2, zone="fc2"), [MOVIE])

    @patch("javdb_app.load_session", return_value=SESSION)
    @patch("javdb_app._run_client")
    def test_protocol_rejection_pauses_only_automatic_requests(self, client, _session):
        with patch.object(javdb_app, "_upgrade_until", 0), patch.object(javdb_app, "monotonic", return_value=10) as clock:
            client.return_value = {"status": "upgrade_required", "error": "private"}
            self.assertEqual(javdb_app.request_login_challenge(), {"status": "upgrade_required", "logged_in": False})
            diagnostics = {}
            self.assertEqual(javdb_app.fetch_latest(10, diagnostics=diagnostics), [])
            self.assertEqual(diagnostics, {"app": "upgrade_required"})
            self.assertEqual(javdb_app.fetch_search("Example", 1), [])
            self.assertEqual(javdb_app.fetch_detail(SESSION, "Example1"), {})
            self.assertEqual(javdb_app.check_preview("Example1"), {"status": "upgrade_required"})
            client.assert_called_once()
            self.assertEqual(javdb_app.probe_app_api(), {"status": "upgrade_required"})
            self.assertEqual(javdb_app.check_app_api(), {"status": "upgrade_required", "logged_in": False})
            self.assertEqual(client.call_count, 3)
            clock.return_value += javdb_app.UPGRADE_RETRY_SECONDS
            client.return_value = {"status": "ok", "movies": [MOVIE]}
            self.assertEqual(javdb_app.fetch_latest(1), [MOVIE])
            self.assertEqual(client.call_count, 4)

    @patch("javdb_app.load_session", return_value=SESSION)
    @patch("javdb_app._run_client")
    def test_manual_recheck_can_resume_lists_and_report_protocol_change_after_auth(self, client, _session):
        with patch.object(javdb_app, "_upgrade_until", float("inf")):
            client.side_effect = lambda op, *_args, **_kwargs: (
                {"status": "ok"} if op == "check" else {"status": "upgrade_required"}
            )
            result = javdb_app.check_app_api()
            self.assertTrue(result["logged_in"])
            self.assertEqual(result["status"], "upgrade_required")
            self.assertTrue(all(zone["status"] == "upgrade_required" for zone in result["zones"].values()))
            client.side_effect = None
            client.return_value = {"status": "ok", "movies": [MOVIE]}
            self.assertEqual(javdb_app.check_app_api()["status"], "ready")
            self.assertEqual(javdb_app.fetch_latest(1), [MOVIE])

    @patch("javdb_app.load_session", return_value=SESSION)
    @patch("javdb_app._request", return_value={"status": "auth_required"})
    def test_rejected_session_is_distinct_from_network_failure(self, _request, _session):
        self.assertEqual(javdb_app.check_app_api(), {"status": "session_expired", "logged_in": False})
        diagnostics = {}
        self.assertEqual(javdb_app.fetch_latest(60, diagnostics=diagnostics), [])
        self.assertEqual(diagnostics, {"app": "session_expired"})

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

    @patch("javdb_app.load_session", return_value=SESSION)
    @patch("javdb_app._request")
    def test_preview_accepts_only_the_official_javdb_preview_endpoint(self, request, _session):
        path = "/api/v1/movies/ttm3u8/preview/1234/0/720p.m3u8"
        url = f"https://javdb.com{path}?t=123&sign=test"
        request.return_value = {"status": "ok", "url": url}
        self.assertEqual(javdb_app.check_preview("Example1"), {"status": "available", "url": url})
        request.assert_called_once_with("preview", SESSION, movie_id="Example1", timeout=javdb_app.LATEST_APP_TIMEOUT)
        for bad in (f"https://javdb.com.evil.test{path}", "https://javdb.com/a.m3u8"):
            request.return_value = {"status": "ok", "url": bad}
            self.assertEqual(javdb_app.check_preview("Example1"), {"status": "unavailable"})
        request.return_value = {"status": "ok", "url": None}
        self.assertEqual(javdb_app.check_preview("Example1"), {"status": "missing"})
        request.return_value = {"status": "auth_required"}
        self.assertEqual(javdb_app.check_preview("Example1"), {"status": "session_expired"})

    @patch("javdb_app.subprocess.run")
    def test_login_passes_password_only_on_stdin_and_persists_token(self, run):
        password = " 密碼+&=%#?! "

        def reply(argv, **kwargs):
            payload = json.loads(kwargs["input"])
            self.assertEqual(Path(payload["device_path"]), path.with_name("javdb-app-device.json"))
            self.assertNotIn("device_secret", payload)
            if payload["operation"] == "login":
                self.assertEqual(payload["username"], "user@example.test")
                self.assertEqual(payload["password"], password)
                self.assertEqual(payload["captcha"], "code")
                self.assertEqual(payload["captcha_key"], "upstream-key")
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
                result = javdb_app.login_and_test(" user@example.test ", password, self.issue_challenge(), " code ")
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
                self.assertEqual(javdb_app.login_and_test("example", "password", self.issue_challenge(), "code"),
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
        for status in ("route_unavailable", "login_timeout", "login_rejected", "login_transport_error",
                       "upgrade_required", "device_store_failed", "captcha_expired"):
            with self.subTest(status=status):
                request.return_value = {"status": status, "error": "private"}
                self.assertEqual(javdb_app.login_and_test("example", "password", self.issue_challenge(), "code"),
                                 {"status": status, "logged_in": False})
        request.return_value = {"status": "login_http_error", "http_status": 403, "error": "private"}
        self.assertEqual(javdb_app.login_and_test("example", "password", self.issue_challenge(), "code"),
                         {"status": "login_http_error", "http_status": 403, "logged_in": False})


class JavdbAppRoutingTests(unittest.IsolatedAsyncioTestCase):
    @patch.object(javdb, "_runtime_options", return_value={"app_api_enabled": True})
    @patch.object(javdb_app, "load_session", return_value=SESSION)
    @patch.object(javdb_app, "_run_client", return_value={"status": "upgrade_required"})
    @patch.object(javdb, "_fetch_list_only", new_callable=AsyncMock)
    @patch.object(fc2, "_legacy_latest", new_callable=AsyncMock)
    async def test_protocol_change_falls_back_across_sources(self, legacy, web, client, _session, _opts):
        with patch.object(javdb_app, "_upgrade_until", 0):
            web.return_value = [{"code": "TEST-001"}]
            diagnostic = {}
            rows = await javdb.get_latest(max_results=1, diagnostics=diagnostic)
            self.assertEqual(rows[0]["code"], "TEST-001")
            self.assertEqual(diagnostic["zones"]["censored"], {"app": "upgrade_required", "web": True})
            web.return_value = (rows, "ok")
            self.assertEqual(await javdb.search_list("Example", "keyword"), rows)
            legacy.return_value = [{"code": "FC2-PPV-5000000"}]
            diagnostic = {}
            self.assertEqual(await fc2.get_latest(max_results=1, diagnostics=diagnostic), legacy.return_value)
            self.assertEqual(diagnostic, {"requested": 1, "returned": 1, "app": "upgrade_required", "legacy": True})
            client.assert_called_once()

    @patch.object(javdb, "_runtime_options", return_value={"latest_mixed": True, "app_api_enabled": True})
    @patch.object(javdb_app, "load_session", return_value=SESSION)
    @patch.object(javdb_app, "_browse_recent")
    @patch.object(javdb, "_fetch_list_only", new_callable=AsyncMock)
    async def test_mixed_homepage_collects_120_across_multiple_app_pages(self, web, browse, _session, _opts):
        def page(_session, page, limit, _timeout, *, zone):
            return {"status": "ok", "movies": [
                {**MOVIE, "id": f"{zone}{n}", "number": f"{zone}-{n:03d}"}
                for n in range((page - 1) * limit, page * limit)
            ]}
        browse.side_effect = page
        diagnostic = {}
        rows = await javdb.get_latest(max_results=120, diagnostics=diagnostic)
        self.assertEqual(len(rows), 120)
        self.assertEqual(sum(row["javdb_zone"] == "uncensored" for row in rows), 60)
        self.assertEqual({call.args[1] for call in browse.call_args_list}, {1, 2})
        self.assertEqual(diagnostic["returned"], 120)
        web.assert_not_awaited()

    @patch.object(javdb, "_runtime_options", return_value={"latest_mixed": True, "app_api_enabled": True, "flaresolverr_url": "http://example.test:8191"})
    @patch.object(javdb_app, "load_session", return_value=SESSION)
    @patch.object(javdb_app, "_browse_recent", return_value={"status": "auth_required"})
    @patch.object(javdb, "_fetch_html", new_callable=AsyncMock)
    @patch.object(javdb, "_parse_list")
    async def test_expired_app_session_reports_web_fallback_and_web_latest_paginates(self, parse, fetch, _browse, _session, _opts):
        fetch.side_effect = lambda url, *_args, **_kwargs: (url, 200, None)
        parse.side_effect = lambda url: [{"code": f"{url}-{i}"} for i in range(40)]
        diagnostic = {}
        rows = await javdb.get_latest(max_results=120, diagnostics=diagnostic)
        self.assertEqual(len(rows), 120)
        self.assertEqual(diagnostic["zones"]["uncensored"], {"app": "session_expired", "web": True})
        self.assertEqual(sum("page=2" in c.args[0] for c in fetch.await_args_list), 2)

    @patch("config_manager.load", return_value={"javdb_app_enabled": True, "javdb_flaresolverr_url": "http://example.test:8191"})
    @patch("scrapers.load_session", return_value=SESSION)
    @patch.object(javdb, "fetch_detail", new_callable=AsyncMock)
    @patch.object(javdb, "fetch_app_detail", new_callable=AsyncMock, return_value=None)
    async def test_app_background_enrichment_does_not_fall_back_to_web(self, app, web, _session, _config):
        rows = await enrich([{"source": "javdb", "url": "https://javdb.com/v/Example1"}], app_only=True)
        self.assertEqual(rows, [None])
        app.assert_awaited_once()
        web.assert_not_awaited()

    def test_app_images_use_public_web_cdn(self):
        for app_folder, public_folder in (("covers", "covers"), ("small_covers", "thumbs"), ("samples", "samples")):
            self.assertEqual(
                javdb._app_image(f"https://tp.mllsh.com/app_path1/{app_folder}/ab/Example1.jpg"),
                f"https://c0.jdbstatic.com/{public_folder}/ab/Example1.jpg",
            )
        self.assertEqual(javdb._app_image("https://tp.mllsh.com.evil.test/app_path1/covers/ab/Example1.jpg"), "")
        self.assertEqual(javdb._app_image("https://tp.mllsh.com/app_path1/covers/ab/../bad.jpg"), "")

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
            **MOVIE, "type": 1, "actors": [{"name": "Example Actor", "avatar_url": image}],
            "tags": [{"name": "Example Tag"}], "synopsis": "Example overview",
            "preview_images": [{"large_url": image}], "has_preview_images": True, "has_preview_video": True,
            "can_play": True, "crack_model": {"key": "ltx"},
            "magnets": [{"hash": "a" * 40, "name": "Example-LTX", "cnsub": True},
                        {"hash": "b" * 40, "name": "EXAMPLE-LTXOTHER"}],
        }
        row = await javdb.fetch_app_detail("https://javdb.com/v/Example1", SESSION)
        self.assertEqual(row["javdb_zone"], "uncensored")
        self.assertEqual(row["actors"], [{"name": "Example Actor", "avatar": image}])
        self.assertEqual(row["samples"], [image])
        self.assertEqual(row["description"], "Example overview")
        self.assertTrue(row["magnets"][0]["subtitle"])
        self.assertTrue(row["magnets"][0]["is_ltx"])
        self.assertFalse(row["magnets"][1]["is_ltx"])
        self.assertTrue(row["javdb_ltx_playable"])
        self.assertTrue(row["has_ltx_magnet"])
        self.assertEqual(row["javdb_preview_id"], "Example1")
        self.assertNotIn("preview_video_url", row)
        fetch.return_value.update(actors=None, tags=None)
        row = await javdb.fetch_app_detail("https://javdb.com/v/Example1", SESSION)
        self.assertEqual(row["actors"], [])
        self.assertEqual(row["samples"], [image])
        fetch.return_value["preview_images"] = []
        self.assertIsNone(await javdb.fetch_app_detail("https://javdb.com/v/Example1", SESSION))

    @patch.object(javdb, "app_enabled", return_value=True)
    @patch.object(javdb_app, "fetch_latest")
    @patch.object(fc2._sukebei, "fetch_fc2_latest", new_callable=AsyncMock)
    async def test_fc2_app_latest_normalizes_number_and_skips_other_sources_when_full(self, legacy, latest, _enabled):
        latest.return_value = [{**MOVIE, "number": "FC2-1234567"}]
        rows = await fc2.get_latest(max_results=1)
        self.assertEqual(rows[0]["code"], "FC2-PPV-1234567")
        self.assertEqual(rows[0]["javdb_zone"], "fc2")
        self.assertEqual(rows[0]["sources"], ["FC2", "JavDB"])
        latest.assert_called_once_with(1, zone="fc2")
        legacy.assert_not_awaited()

    @patch.object(javdb, "app_enabled", return_value=True)
    @patch.object(javdb_app, "load_session", return_value=SESSION)
    @patch.object(javdb_app, "_browse_recent")
    @patch.object(fc2, "_legacy_latest", new_callable=AsyncMock)
    async def test_fc2_homepage_collects_200_rows_in_five_app_pages(self, legacy, browse, _session, _enabled):
        import main

        def page(_session, index, limit, _timeout, *, zone):
            return {"status": "ok", "movies": [
                {**MOVIE, "id": f"{zone}{n}", "number": f"FC2-{5000000 + n}"}
                for n in range((index - 1) * limit, index * limit)
            ]}

        browse.side_effect = page
        config = {"latest_sources": ["fc2"], "latest_limits": {"fc2": 250}}
        with patch.object(main, "load_config", return_value=config):
            response = await main.api_latest("fc2")
        self.assertTrue(response["success"])
        rows = response["results"]
        self.assertEqual(len(rows), 200)
        self.assertEqual(len({row["code"] for row in rows}), 200)
        self.assertEqual([(c.args[1:3], c.kwargs["zone"]) for c in browse.call_args_list],
                         [((i, 40), "fc2") for i in range(1, 6)])
        self.assertEqual(response["fc2_latest"], {"requested": 200, "returned": 200, "app": "ready", "legacy": False})
        legacy.assert_not_awaited()

    @patch.object(javdb, "app_enabled")
    @patch.object(javdb_app, "load_session", return_value=SESSION)
    @patch.object(javdb_app, "_browse_recent", return_value={"status": "auth_required"})
    @patch.object(fc2, "_legacy_latest", new_callable=AsyncMock)
    async def test_fc2_legacy_stays_at_100_with_api_disabled_or_expired(self, legacy, browse, _session, enabled):
        legacy.return_value = [{"code": f"FC2-PPV-{5000000 + i}"} for i in range(100)]
        for app_on, status, requested in [(False, "disabled", 100), (True, "session_expired", 200)]:
            with self.subTest(app=status):
                enabled.return_value = app_on
                diagnostics = {}
                rows = await fc2.get_latest(max_results=200, diagnostics=diagnostics)
                self.assertEqual(len(rows), 100)
                self.assertEqual(diagnostics, {"requested": requested, "returned": 100, "app": status, "legacy": True})
                legacy.assert_awaited_with(None, 100, set(), 100)
        browse.assert_called_once()

    @patch.object(javdb, "app_enabled", return_value=True)
    @patch.object(javdb_app, "fetch_latest")
    @patch.object(fc2, "_sukebei_enabled", return_value=True)
    @patch.object(fc2._sukebei, "fetch_fc2_latest", new_callable=AsyncMock)
    @patch.object(fc2, "_enrich_list_missav", new_callable=AsyncMock, side_effect=lambda items, _proxy: items)
    @patch.object(fc2, "_schedule_prewarm")
    async def test_fc2_app_latest_keeps_metadata_when_legacy_source_supplies_missing_rows(
            self, _prewarm, _enrich, legacy, _legacy_enabled, latest, _enabled):
        latest.return_value = [{**MOVIE, "number": "FC2-1234567"}]
        legacy.return_value = [{"code": "FC2-PPV-1234567", "title": "Legacy title"},
                               {"code": "FC2-PPV-1234566", "title": "Supplement"}]
        rows = await fc2.get_latest(max_results=2)
        self.assertEqual([row["title"] for row in rows], [MOVIE["title"], "Supplement"])

    @patch.object(javdb, "app_enabled", return_value=True)
    @patch.object(javdb_app, "fetch_search")
    @patch.object(fc2, "fetch_detail", new_callable=AsyncMock, return_value=None)
    async def test_fc2_app_search_requires_exact_number_before_skipping_fallback(self, legacy, search, _enabled):
        search.return_value = [{**MOVIE, "number": "FC2-1234567"}]
        rows = await fc2.search_list("FC2 PPV 1234567", "code", max_results=1)
        self.assertEqual(rows[0]["code"], "FC2-PPV-1234567")
        search.assert_called_once_with("FC2-1234567", 20, zone="fc2")
        legacy.assert_not_awaited()
        await fc2.search_list("FC2-1234568", "code", max_results=1)
        legacy.assert_awaited_once()

    def test_fc2_aliases_merge_without_losing_app_metadata(self):
        web = {"code": "FC2-7654321", "source": "JavBus", "url": "https://example.test/item"}
        app = {"code": "FC2-PPV-7654321", "source": "JavDB", "url": "https://javdb.com/v/Example1",
               "sources": ["FC2", "JavDB"], "has_ltx_magnet": True, "javdb_preview_id": "Example1"}
        rows = _merge_lists([("javbus", [web]), ("fc2", [app])])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["javdb_preview_id"], "Example1")
        self.assertTrue(rows[0]["has_ltx_magnet"])
        self.assertEqual(rows[0]["sources"], ["JavBus", "FC2", "JavDB"])

    def test_multisource_merge_keeps_metadata_from_partially_populated_sources(self):
        link = "magnet:?xt=urn:btih:" + "a" * 40
        primary = {"code": "TEST-001", "title": "Primary", "source": "JavBus", "url": "https://example.test/bus",
                   "actors": [{"name": "Actor One"}], "tags": ["first"], "samples": ["one"],
                   "magnets": [{"link": link, "name": "Primary magnet"}]}
        dmm = {"code": "TEST001", "source": "DMM/FANZA", "url": "https://example.test/dmm",
               "description": "DMM description", "tags": ["first", "second"], "samples": ["two"],
               "actors": [{"name": "actor one", "avatar": "portrait"}, {"name": "Actor Two"}]}
        javdb = {"code": "TEST 001", "source": "JavDB", "url": "https://example.test/javdb",
                 "magnets": [{"link": link + "&tr=tracker", "is_ltx": True}],
                 "sources": ["JavDB", "AVSOX"], "source_urls": {"AVSOX": "https://example.test/avsox"}}
        row, = _merge_lists([("dmm", [dmm]), ("javdb", [javdb]), ("javbus", [primary])])
        self.assertEqual(row["title"], "Primary")
        self.assertEqual(row["description"], "DMM description")
        self.assertEqual(row["actors"], [{"name": "Actor One", "avatar": "portrait"}, {"name": "Actor Two"}])
        self.assertEqual(row["tags"], ["first", "second"])
        self.assertEqual(row["samples"], ["one", "two"])
        self.assertEqual(row["magnets"], [{**primary["magnets"][0], "is_ltx": True}])
        self.assertEqual(row["source_urls"], {"JavBus": primary["url"], "JavDB": javdb["url"],
                                              "AVSOX": javdb["source_urls"]["AVSOX"], "DMM/FANZA": dmm["url"]})
