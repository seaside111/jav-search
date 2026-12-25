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
from scrapers import cached_scrape_detail, _detailcache, _merge_lists, enrich, fc2, javdb, search, search_source_status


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
    def setUp(self):
        self.enterContext(patch.object(javdb_app, "_responses", {}))
        self.enterContext(patch.object(javdb_app, "_blocked", {}))
        self.enterContext(patch.object(javdb_app, "_upgrade_until", 0))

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
                ]
                challenge = javdb_app.request_login_challenge()
                uuid = request.call_args.kwargs["device_id"]
                self.assertTrue(uuid)
                result = javdb_app.login_and_test("user", "password", challenge["challenge_id"], "code")
                self.assertEqual(result["status"], "ready")
                self.assertEqual(request.call_count, 2)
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
    def test_check_does_not_probe_lists(self, run, _session):
        run.return_value = subprocess.CompletedProcess([], 0, b'{"status":"ok"}')
        self.assertEqual(javdb_app.check_app_api(), {"status": "ready", "logged_in": True})
        run.assert_called_once()
        self.assertEqual(json.loads(run.call_args.kwargs["input"])["operation"], "check")

    @patch("javdb_app._browse_recent")
    @patch("javdb_app.load_session", return_value=SESSION)
    def test_latest_only_first_page_and_deduplicates_by_id(self, _session, browse):
        second = {**MOVIE, "id": "Example2", "number": "TEST-002"}
        browse.return_value = {"movies": [MOVIE, MOVIE, second]}
        self.assertEqual(javdb_app.fetch_latest(200), [MOVIE, second])
        browse.assert_called_once_with(SESSION, 1, 20, javdb_app.LATEST_APP_TIMEOUT, zone="censored")

    @patch("javdb_app._browse_recent", return_value={"movies": [MOVIE]})
    @patch("javdb_app.load_session", return_value=SESSION)
    def test_latest_short_page_stops(self, _session, browse):
        self.assertEqual(javdb_app.fetch_latest(2, zone="fc2"), [MOVIE])
        browse.assert_called_once()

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
    def test_manual_recheck_can_resume_lists_without_probing(self, client, _session):
        with patch.object(javdb_app, "_upgrade_until", float("inf")):
            client.side_effect = lambda op, *_args, **_kwargs: (
                {"status": "ok"} if op == "check" else {"status": "upgrade_required"}
            )
            result = javdb_app.check_app_api()
            self.assertTrue(result["logged_in"])
            self.assertEqual(result["status"], "ready")
            client.assert_called_once()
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
    def test_search_leaves_unknown_zones_alone(self, _session, request):
        request.return_value = {"movies": [MOVIE]}
        self.assertEqual(javdb_app.fetch_search("Example", 300), [MOVIE])
        request.assert_called_once_with("search", SESSION, query="Example", zone="all", page=1,
                                        limit=20, timeout=javdb_app.LATEST_APP_TIMEOUT)

    @patch("javdb_app.load_session", return_value=SESSION)
    @patch("javdb_app._request")
    def test_preview_accepts_only_the_official_javdb_preview_endpoint(self, request, _session):
        path = "/api/v1/movies/ttm3u8/preview/1234/0/720p.m3u8"
        url = f"https://javdb.com{path}?t=123&sign=test"
        request.return_value = {"status": "ok", "movie": {**MOVIE, "preview_video_url": url}}
        self.assertEqual(javdb_app.check_preview("Example1"), {"status": "available", "url": url})
        request.assert_called_once_with("detail", SESSION, movie_id="Example1", timeout=javdb_app.LATEST_APP_TIMEOUT)
        for bad in (f"https://javdb.com.evil.test{path}", "https://javdb.com/a.m3u8"):
            request.return_value = {"status": "ok", "movie": {**MOVIE, "preview_video_url": bad}}
            self.assertEqual(javdb_app.check_preview("Example1"), {"status": "unavailable"})
        request.return_value = {"status": "ok", "movie": {**MOVIE, "preview_video_url": None}}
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


class AppRequestBudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(javdb_app, "_session_path", return_value=self.root / "session.json"))
        self.enterContext(patch.object(javdb_app, "_responses", {}))
        self.enterContext(patch.object(javdb_app, "_blocked", {}))
        self.enterContext(patch.object(javdb_app, "_upgrade_until", 0))
        self.enterContext(patch.object(_detailcache, "_DIR", self.root / "cache"))
        self.enterContext(patch.object(_detailcache, "_mem", {}))
        self.client = self.enterContext(patch.object(javdb_app, "_run_client"))
        self.config = {"javdb_app_enabled": True, "sources": ["javdb", "fc2"],
                       "latest_sources": ["javdb"], "latest_limits": {"javdb": 200}}
        self.enterContext(patch("config_manager.load", return_value=self.config))
        self.enterContext(patch("main.load_config", return_value=self.config))
        javdb_app._save_session(SESSION)
        self.item = {"source": "JavDB", "code": MOVIE["number"], "url": "https://javdb.com/v/Example1"}

    async def test_zone_pages_use_separate_cache_entries_and_one_sdk_page(self):
        import main
        self.config.update(javdb_latest_mixed=True, latest_limits={"javdb": 12})
        self.client.return_value = {"status": "ok", "movies": [
            {**MOVIE, "id": f"Example{i}", "number": f"TEST-{i:03d}"} for i in range(20)
        ]}
        for zone, page in (("uncensored", 1), ("censored", 1), ("uncensored", 2), ("uncensored", 1)):
            batch = await main.api_latest("javdb", zone, page)
            self.assertTrue(batch["success"] and batch["has_more"])
            self.assertEqual((batch["zone"], batch["page"], batch["total"]), (zone, page, 20))
            self.assertEqual([row["code"] for row in batch["results"]], [f"TEST-{i:03d}" for i in range(20)])
            self.assertTrue(all(row["javdb_zone"] == zone for row in batch["results"]))
        self.assertEqual([(c.args[0], c.kwargs["zone"], c.kwargs["page"], c.kwargs["limit"])
                          for c in self.client.call_args_list], [
            ("browse", "uncensored", 1, 20), ("browse", "censored", 1, 20), ("browse", "uncensored", 2, 20)])

    async def test_home_sort_separates_cache_for_first_and_later_pages(self):
        import main
        self.client.return_value = {"status": "ok", "movies": [MOVIE]}
        for order in (None, "release", "update", "release"):
            if order:
                self.config["javdb_app_latest_sort"] = order
            for page in (1, 2):
                self.assertTrue((await main.api_latest("javdb", "censored", page))["success"])
        self.assertEqual([(c.args[0], c.kwargs["sort_by"], c.kwargs["page"], c.kwargs["limit"])
                          for c in self.client.call_args_list],
                         [("browse", order, page, 20) for order in ("update", "release") for page in (1, 2)])

    async def test_pending_seed_metadata_uses_only_local_cache_and_reuses_api_page(self):
        import main
        self.client.return_value = {"status": "ok", "movies": [{**MOVIE, "number": "FC2-1234567"}]}
        cache = {"5002408": {"title": "Warmed", "cover": "cover.jpg", "samples": ["sample.jpg"]}}
        with (patch.object(fc2, "_LIST_ENRICH_CACHE", cache),
              patch.object(fc2._missav, "fetch_fc2") as missav,
              patch.object(fc2._sukebei, "fetch_fc2_latest") as seeds):
            batch = await main.api_latest("javdb", "fc2", 2, seed_numbers="5002408,5002409,bad")
            self.assertEqual(batch["seed_metadata"], {"5002408": {"title": "Warmed", "cover": "cover.jpg"}})
            self.assertEqual(batch["total"], 1)
            self.assertNotIn("seed_metadata", await main.api_latest("javdb", "fc2", 2, seed_numbers="5002409"))
            self.config["fc2_missav_enabled"] = False
            self.assertNotIn("seed_metadata", await main.api_latest("javdb", "fc2", 2, seed_numbers="5002408"))
            missav.assert_not_awaited()
            seeds.assert_not_awaited()
            self.client.assert_called_once()
            self.assertEqual(self.client.call_args.kwargs["page"], 2)
            self.assertNotIn("seed_numbers", self.client.call_args.kwargs)

    async def test_zone_pages_filter_conflicts_and_do_not_refill(self):
        import main
        self.client.return_value = {"status": "ok", "movies": [
            {**MOVIE, "movie_type": 0}, {**MOVIE, "id": "Other", "number": "OTHER-002", "movie_type": 1},
            {**MOVIE, "id": "Fc2", "number": "FC2-1234567"},
        ]}
        for zone, code in (("uncensored", "OTHER-002"), ("censored", "TEST-001"), ("fc2", "FC2-PPV-1234567")):
            batch = await main.api_latest("javdb", zone)
            self.assertFalse(batch["has_more"])
            self.assertEqual([row["code"] for row in batch["results"]], [code])
        self.config["latest_sources"] = ["fc2"]
        self.assertEqual((await main.api_latest("fc2", "fc2"))["total"], 1)
        self.assertEqual(self.client.call_count, 3)

    async def test_invalid_zone_requests_never_start_a_list(self):
        import main
        for args in (("javdb", "all", 1), ("javdb", "fc2", 0), ("javdb", None, 2),
                     ("fc2", "fc2", 1), ("javbus", "censored", 1)):
            with self.assertRaises(main.HTTPException):
                await main.api_latest(*args)
        self.config["javdb_app_enabled"] = False
        with self.assertRaises(main.HTTPException):
            await main.api_latest("javdb", "censored")
        self.client.assert_not_called()

    async def test_same_session_first_page_dedup_and_expiry(self):
        import main
        self.client.return_value = {"status": "ok", "movies": [MOVIE]}
        with patch.object(javdb_app, "monotonic", return_value=10) as clock:
            pages = await asyncio.gather(*(main.api_latest("javdb") for _ in range(6)))
            self.assertTrue(all(len(page["results"]) == 1 for page in pages))
            self.client.assert_called_once()
            self.assertEqual(self.client.call_args.kwargs["limit"], 20)
            clock.return_value += 1201
            await main.api_latest("javdb")
            self.assertEqual(self.client.call_count, 2)
            javdb_app._save_session(javdb_app.Session(SESSION.host, SESSION.device_id, "another"))
            await main.api_latest("javdb")
            self.assertEqual(self.client.call_count, 3)

    @patch.object(javdb, "_fetch_list_only", new_callable=AsyncMock, return_value=([], "ok"))
    @patch.object(javdb, "fetch_detail", new_callable=AsyncMock, return_value=None)
    async def test_search_one_call_and_background_zero(self, web_detail, web_search):
        import main
        self.client.return_value = {"status": "ok", "movies": [MOVIE]}
        await search("TEST-001", "code", sources=["javdb"])
        await search_source_status("TEST-001", "code", "javdb")
        with patch.object(fc2, "fetch_detail", new_callable=AsyncMock, return_value=None):
            await search_source_status("FC2-1234567", "code", "fc2")
        await enrich([self.item])
        self.assertEqual(web_search.await_count, 2)
        web_detail.assert_awaited_once()
        for fields in ({}, {"app_only": True}, {"opened": True, "items": [self.item] * 12}):
            await main.api_details(main.DetailsRequest(**{"items": [self.item], **fields}))
        await main.api_detail_resolve(main.ResolveDetailRequest(**self.item))
        web_detail.assert_awaited_once()
        self.assertEqual((await javdb.load_app_magnets("Example1"))["status"], "detail_required")
        self.client.assert_not_called()
        for _ in range(2):
            results = await main.api_search(main.SearchRequest(query="Example", mode="keyword"))
            self.assertEqual(results["total"], 1)
        self.client.assert_called_once()
        self.assertEqual(self.client.call_args.args[0], "search")

    async def test_app_search_pages_preserve_server_order_and_cache(self):
        import main
        movies = [{**MOVIE, "id": f"M{i}", "number": f"TEST-{i:03d}"} for i in range(65)]
        self.client.side_effect = [
            {"status": "ok", "movies": movies},
            {"status": "ok", "movies": [MOVIE, MOVIE], "total_pages": 2},
        ]
        req = main.SearchRequest(query="test", mode="keyword", search_source="javdb_api")
        first = await main.api_search(req)
        self.assertEqual(first["total"], 65)
        self.assertTrue(first["has_more"])
        req.page = 2
        second = await main.api_search(req)
        self.assertEqual(second["total"], 1)
        self.assertFalse(second["has_more"])
        self.assertNotEqual(first["page_key"], second["page_key"])
        self.assertEqual(await main.api_search(req), second)
        self.assertEqual([(c.kwargs["page"], c.kwargs["limit"]) for c in self.client.call_args_list],
                         [(1, 60), (2, 60)])

    async def test_app_search_short_filtered_page_and_failure(self):
        import main
        self.client.side_effect = [
            {"status": "ok", "movies": [{**MOVIE, "number": "TEST-002"}]},
            {"status": "ok", "movies": [MOVIE]},
            {"status": "request_timeout"},
            {"status": "ok", "movies": []},
        ]
        req = main.SearchRequest(query="TEST-001", search_source="javdb_api")
        first = await main.api_search(req)
        self.assertEqual(first["results"], [])
        self.assertTrue(first["has_more"])
        req.page = 2
        self.assertEqual((await main.api_search(req))["results"][0]["code"], "TEST-001")
        req.page = 3
        self.assertFalse((await main.api_search(req))["success"])
        req.page = 4
        self.assertFalse((await main.api_search(req))["has_more"])
        req.search_source = "all"
        with self.assertRaises(main.HTTPException):
            await main.api_search(req)

    async def test_explicit_search_channel_applies_to_list_and_opened_detail(self):
        import main
        self.client.return_value = {"status": "ok", "movies": [MOVIE]}
        with (patch.object(javdb, "_fetch_list_only", return_value=([dict(self.item)], "ok")) as web,
              patch.object(javdb, "fetch_detail", return_value={**self.item, "title": "Web"}) as detail,
              patch.object(fc2, "search_list", return_value=[]) as independent):
            result = await main.api_search(main.SearchRequest(query="TEST-001", search_source="javdb_web"))
            self.assertTrue(result["results"][0]["javdb_web"])
            response = await main.api_details(main.DetailsRequest(items=[self.item], opened=True, javdb_web=True))
            self.assertEqual(response["results"][0]["title"], "Web")
            detail.assert_awaited_once()
            self.client.assert_not_called()
            result = await main.api_search(main.SearchRequest(query="TEST-001", search_source="javdb_api"))
            self.assertEqual(result["results"][0]["source"], "JavDB")
            self.assertEqual(result["total"], 1)
            self.assertEqual(self.client.call_args.args[0], "search")
            self.assertEqual(self.client.call_args.kwargs["limit"], 60)
            web.assert_awaited_once()
            independent.assert_not_awaited()
            await main.api_search(main.SearchRequest(query="TEST-001", search_source="fc2"))
            independent.assert_awaited_once()
            self.assertFalse(independent.await_args.kwargs.get("allow_app"))
            self.client.assert_called_once()

    async def test_disabled_or_unsupported_source_never_broadens_search(self):
        import main
        with patch("main.search") as search_all:
            for source, mode in (("javbus", "auto"), ("javdb_api", "actor"), ("javdb_api", "code")):
                if mode == "code":
                    self.config["javdb_app_enabled"] = False
                with self.assertRaises(main.HTTPException):
                    await main.api_search(main.SearchRequest(query="Example", mode=mode, search_source=source))
            search_all.assert_not_awaited()
            self.client.assert_not_called()

    async def test_seed_page_is_direct_only_and_independent_of_javdb(self):
        import main
        seeds = [{"code": f"FC2-PPV-{n}", "source": "FC2"} for n in (999999, 1000000)]
        with (patch.object(fc2._sukebei, "fetch_fc2_latest", return_value=seeds) as direct,
              patch.object(fc2, "_legacy_latest") as legacy,
              patch.object(fc2, "_fetch_fc2ppvdb_latest") as shield,
              patch.object(fc2, "_missav_enabled", return_value=True),
              patch.object(fc2, "_LIST_ENRICH_CACHE", {"1000000": {"title": "Cached"}}),
              patch.object(fc2, "_schedule_prewarm") as warm):
            rows = (await main.api_fc2_seeds())["results"]
            self.assertEqual([r["code"] for r in rows], ["FC2-PPV-1000000", "FC2-PPV-999999"])
            self.assertEqual(rows[0]["title"], "Cached")
            self.assertTrue(rows[0]["fc2_seed"])
            url = "https://fc2ppvdb.com/articles/1000000"
            request = main.DetailsRequest(opened=True, items=[{**rows[0], "url": url}])
            detail = (await main.api_details(request))["results"][0]
            self.assertEqual(detail["title"], "Cached")
            direct.assert_awaited_once_with(None, limit=100, max_pages=1)
            warm.assert_called_once()
            direct.side_effect = asyncio.TimeoutError
            self.assertEqual((await main.api_fc2_seeds())["results"], [])
            for change in ({"fc2_latest_use_sukebei": False}, {"show_latest": False},
                           {"javdb_app_enabled": False}, {"latest_sources": ["javbus"]}):
                with patch.dict(self.config, change):
                    self.assertTrue((await main.api_fc2_seeds())["disabled"])
            self.assertEqual(direct.await_count, 2)
            legacy.assert_not_awaited()
            shield.assert_not_awaited()
            self.client.assert_not_called()

    async def test_background_web_fallback_and_url_cache_with_app_on_and_off(self):
        for enabled in (True, False):
            self.config["javdb_app_enabled"] = enabled
            item = {**self.item, "url": self.item["url"] + str(int(enabled))}
            detail = {**item, "title": "Web detail", "detail_loaded": True}
            with (patch.object(javdb, "_fetch_list_only", return_value=([item], "ok")) as web_search,
                  patch.object(javdb, "fetch_detail", return_value=detail) as web_detail):
                rows, status = await search_source_status(item["code"], "code", "javdb")
                self.assertEqual((rows, status), ([item], "ok"))
                self.assertEqual(await enrich(rows), [detail])
                self.assertEqual(await enrich(rows), [detail])
                web_search.assert_awaited_once()
                web_detail.assert_awaited_once()
        self.client.assert_not_called()

    async def test_code_cache_checks_session_source_identity_and_expiry(self):
        url = self.item["url"]
        key = javdb.app_cache_key(SESSION, url)
        detail = {**self.item, "title": "App detail", "detail_loaded": True}
        _detailcache.put(key, detail)
        _detailcache._mem.clear()
        self.config["javdb_app_enabled"] = False
        self.assertEqual(await cached_scrape_detail("TEST001", ["javbus", "javdb"]), detail)
        self.assertIsNone(await cached_scrape_detail("TEST001", ["javbus"]))
        self.assertIsNone(await cached_scrape_detail("TEST002", ["javdb"]))
        self.assertEqual(await enrich([self.item]), [detail])
        with patch("scrapers.load_session", return_value=javdb_app.Session(SESSION.host, "other", "other")):
            self.assertIsNone(await cached_scrape_detail("TEST001", ["javdb"]))
        web = {**detail, "title": "Web"}
        _detailcache.put(url, web)
        with patch("scrapers.load_session", return_value=None):
            self.assertEqual(await cached_scrape_detail("TEST001", ["javdb"]), web)
        with patch.object(_detailcache, "_TTL", 0):
            self.assertIsNone(await cached_scrape_detail("TEST001", ["javdb"]))
        self.client.assert_not_called()

    async def test_watch_folder_uses_cache_before_lookup_then_javbus_before_web(self):
        import intake
        import library
        from io import BytesIO
        from PIL import Image
        image = BytesIO()
        Image.new("RGB", (750, 500), "blue").save(image, format="JPEG")
        config = {**self.config, "sources": ["javdb", "javbus"], "scrape_translate_enabled": False,
                  "scrape_actor_images_enabled": False, "emby_actor_sync_enabled": False}
        video = self.root / "TEST-001.mp4"
        video.write_bytes(b"fixture")
        detail = {**self.item, "title": "Test Movie", "cover": "https://example.test/test.jpg",
                  "detail_loaded": True, "actors": [], "tags": []}
        key = javdb.app_cache_key(SESSION, detail["url"])
        _detailcache.put(key, detail)
        order = []
        async def miss(*args, **kwargs):
            order.append("javbus")
            return []
        async def web(*args, **kwargs):
            order.append("javdb")
            return [self.item], "ok"
        with (patch.object(intake, "resolve_for_file", return_value=(None, None)),
              patch.object(library, "_fetch_cover", return_value=image.getvalue()),
              patch("scrapers.javbus.search_list", side_effect=miss),
              patch.object(javdb, "_fetch_list_only", side_effect=web),
              patch.object(javdb, "fetch_detail", return_value=detail) as fetch):
            first = await library._scrape_one(str(video), False, config)
            self.assertTrue(first["success"], first)
            self.assertEqual(order, [])
            fetch.assert_not_awaited()
            _detailcache.discard(key)
            second = await library._scrape_one(str(video), True, config)
            self.assertTrue(second["success"], second)
            self.assertEqual(order, ["javbus", "javdb"])
            fetch.assert_awaited_once()
            self.assertTrue(video.with_suffix(".nfo").exists())
            self.assertTrue((self.root / "poster.jpg").exists())
        self.client.assert_not_called()

    async def test_open_detail_then_magnets_and_reopen_from_disk(self):
        import main
        preview = "https://javdb.com/api/v1/movies/ttm3u8/preview/1/0/720p.m3u8?sign=test"
        self.client.side_effect = [
            {"status": "ok", "movie": {**MOVIE, "magnets_count": 1, "preview_video_url": preview}},
            {"status": "ok", "magnets": [{"hash": "a" * 40, "name": "Example-LTX"}]},
        ]
        req = main.DetailsRequest(items=[self.item], opened=True)
        details = await asyncio.gather(main.api_details(req), main.api_details(req))
        self.assertTrue(details[0]["results"][0]["javdb_magnets_pending"])
        self.assertEqual(javdb_app.check_preview("Example1")["url"], preview)
        self.client.assert_called_once()
        response = await main.api_javdb_app_magnets("Example1")
        self.assertTrue(json.loads(response.body)["magnets"][0]["is_ltx"])
        _detailcache._mem.clear()
        javdb_app._responses.clear()
        reopened = (await main.api_details(req))["results"][0]
        self.assertTrue(reopened["has_ltx_magnet"])
        self.assertFalse(reopened["javdb_magnets_pending"])
        self.assertEqual(len((await javdb.load_app_magnets("Example1"))["magnets"]), 1)
        self.assertEqual([c.args[0] for c in self.client.call_args_list], ["detail", "magnets"])

    async def test_explicit_zero_magnets_stops_after_detail(self):
        self.client.return_value = {"status": "ok", "movie": {**MOVIE, "magnets_count": 0}}
        detail = (await enrich([self.item], interactive=True))[0]
        self.assertFalse(detail["javdb_magnets_pending"])
        self.assertEqual((await javdb.load_app_magnets("Example1"))["magnets"], [])
        self.client.assert_called_once()

    async def test_restriction_stops_queued_requests_and_survives_restart(self):
        self.client.return_value = {"status": "access_restricted"}
        rows = await asyncio.gather(*(asyncio.to_thread(javdb_app.fetch_search, str(i), 20) for i in range(8)))
        self.assertTrue(all(not row for row in rows))
        javdb_app._blocked.clear()
        self.assertEqual(javdb_app.app_status(), "access_restricted")
        self.assertEqual(javdb_app.fetch_latest(20), [])
        self.assertEqual(javdb_app.fetch_detail(SESSION, "Example1"), {})
        self.assertEqual(javdb_app.check_preview("Example1")["status"], "access_restricted")
        self.assertEqual(javdb_app.check_app_api()["status"], "access_restricted")
        self.assertEqual(javdb_app.request_login_challenge()["status"], "access_restricted")
        self.client.assert_called_once()


class JavdbAppRoutingTests(unittest.IsolatedAsyncioTestCase):
    @patch.object(javdb, "_runtime_options", return_value={"app_api_enabled": True})
    @patch.object(javdb_app, "load_session", return_value=SESSION)
    @patch.object(javdb_app, "_run_client", return_value={"status": "upgrade_required"})
    @patch.object(javdb, "_fetch_list_only", new_callable=AsyncMock)
    @patch.object(fc2, "_legacy_latest", new_callable=AsyncMock)
    async def test_protocol_change_stops_without_web_or_legacy_retries(self, legacy, web, client, _session, _opts):
        with patch.object(javdb_app, "_upgrade_until", 0):
            diagnostic = {}
            self.assertEqual(await javdb.get_latest(max_results=1, diagnostics=diagnostic), [])
            self.assertEqual(diagnostic["zones"]["censored"], {"app": "upgrade_required"})
            self.assertEqual(await javdb.search_list("Example", "keyword", allow_app=True), [])
            self.assertEqual(await fc2.get_latest(max_results=1, diagnostics=diagnostic), [])
            self.assertEqual(diagnostic["app"], "upgrade_required")
            self.assertFalse(diagnostic["legacy"])
            web.assert_not_awaited()
            legacy.assert_not_awaited()
            client.assert_called_once()

    @patch.object(javdb, "_runtime_options", return_value={"latest_mixed": True, "app_api_enabled": True})
    @patch.object(javdb_app, "load_session", return_value=SESSION)
    @patch.object(javdb_app, "_browse_recent")
    @patch.object(javdb, "_fetch_list_only", new_callable=AsyncMock)
    async def test_mixed_homepage_splits_one_budget_even_with_large_saved_limit(self, web, browse, _session, _opts):
        def page(_session, page, limit, _timeout, *, zone):
            return {"status": "ok", "movies": [
                {**MOVIE, "id": f"{zone}{n}", "number": f"{zone}-{n:03d}"}
                for n in range((page - 1) * limit, page * limit)
            ]}
        browse.side_effect = page
        diagnostic = {}
        rows = await javdb.get_latest(max_results=120, diagnostics=diagnostic)
        self.assertEqual(len(rows), 20)
        self.assertEqual(sum(row["javdb_zone"] == "uncensored" for row in rows), 10)
        self.assertEqual([call.args[1:3] for call in browse.call_args_list], [(1, 10), (1, 10)])
        self.assertEqual(diagnostic["returned"], 20)
        web.assert_not_awaited()

    @patch.object(javdb, "_runtime_options", return_value={"latest_mixed": True, "app_api_enabled": True, "flaresolverr_url": "http://example.test:8191"})
    @patch.object(javdb_app, "load_session", return_value=SESSION)
    @patch.object(javdb_app, "_browse_recent", return_value={"status": "auth_required"})
    @patch.object(javdb, "_fetch_html", new_callable=AsyncMock)
    async def test_expired_app_session_stops_without_loading_web_pages(self, fetch, _browse, _session, _opts):
        diagnostic = {}
        rows = await javdb.get_latest(max_results=120, diagnostics=diagnostic)
        self.assertEqual(rows, [])
        self.assertEqual(diagnostic["zones"]["uncensored"], {"app": "session_expired"})
        fetch.assert_not_awaited()

    @patch("config_manager.load", return_value={"javdb_app_enabled": True, "javdb_flaresolverr_url": "http://example.test:8191"})
    @patch("scrapers.load_session", return_value=SESSION)
    @patch.object(javdb, "fetch_detail", new_callable=AsyncMock)
    @patch.object(javdb, "fetch_app_detail", new_callable=AsyncMock, return_value=None)
    async def test_app_foreground_failure_and_batches_do_not_fall_back_to_web(self, app, web, _session, _config):
        items = [{"source": "javdb", "url": "https://javdb.com/v/Example1"}]
        self.assertEqual(await enrich(items, interactive=True), [None])
        self.assertEqual(await enrich(items * 2, interactive=True), [None, None])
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
    async def test_short_app_result_does_not_trigger_web(self, web, _fetch, _enabled):
        rows = await javdb.get_latest(max_results=1)
        self.assertEqual(rows[0]["javdb_zone"], "censored")
        self.assertEqual(rows[0]["javdb_updated_at"], "2026-11-05")
        web.assert_not_awaited()
        web.return_value = [{"code": "WEB-001"}, {"code": "WEB-002"}]
        self.assertEqual(len(await javdb.get_latest(max_results=2)), 1)
        web.assert_not_awaited()

    @patch.object(javdb, "_runtime_options", return_value={"latest_mixed": True, "app_api_enabled": True})
    @patch.object(javdb_app, "fetch_latest")
    @patch.object(javdb, "_fetch_list_only", new_callable=AsyncMock)
    async def test_mixed_latest_never_refills_a_missing_zone(self, web, fetch, _options):
        fetch.side_effect = lambda _limit, *, zone: [
            MOVIE, {**MOVIE, "id": "Example2", "number": "TEST-002"},
        ][:_limit] if zone == "censored" else []
        web.return_value = [{"code": "UNC-001", "url": "https://javdb.com/v/Unc1"}]
        rows = await javdb.get_latest(max_results=2)
        self.assertEqual([row["javdb_zone"] for row in rows], ["censored"])
        self.assertEqual([row["code"] for row in rows], ["TEST-001"])
        self.assertEqual({call.kwargs["zone"] for call in fetch.call_args_list},
                         {"censored", "uncensored"})
        web.assert_not_awaited()

    @patch.object(javdb, "_runtime_options", return_value={"latest_mixed": True, "app_api_enabled": True})
    @patch.object(javdb, "_latest_for_zone", new_callable=AsyncMock)
    async def test_mixed_app_uses_the_selected_date(self, fetch, _options):
        zones = [
            [{"code": "OLD-001", "release_date": "2020-01-01", "javdb_updated_at": "2026-12-20"}],
            [{"code": "NEW-001", "release_date": "2026-12-10", "javdb_updated_at": "2026-12-10"}],
        ]
        for order, expected in (("update", ["OLD-001", "NEW-001"]), ("release", ["NEW-001", "OLD-001"])):
            with patch("config_manager.load", return_value={"javdb_app_latest_sort": order}):
                fetch.side_effect = zones
                rows = await javdb.get_latest(max_results=2)
                self.assertEqual([row["code"] for row in rows], expected)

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
        partial = await javdb.fetch_app_detail("https://javdb.com/v/Example1", SESSION)
        self.assertEqual(partial["samples"], [])
        self.assertEqual(len(partial["magnets"]), 2)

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
    async def test_fc2_homepage_only_one_page(self, legacy, browse, _session, _enabled):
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
        self.assertEqual(len(rows), 20)
        self.assertEqual(len({row["code"] for row in rows}), 20)
        self.assertEqual([(c.args[1:3], c.kwargs["zone"]) for c in browse.call_args_list], [((1, 20), "fc2")])
        self.assertEqual(response["fc2_latest"], {"requested": 20, "returned": 20, "app": "ready",
                                                  "legacy": False, "has_more": True})
        legacy.assert_not_awaited()

    @patch.object(javdb, "app_enabled")
    @patch.object(javdb_app, "load_session", return_value=SESSION)
    @patch.object(javdb_app, "_browse_recent", return_value={"status": "auth_required"})
    @patch.object(fc2, "_legacy_latest", new_callable=AsyncMock)
    async def test_fc2_legacy_only_when_disabled(self, legacy, browse, _session, enabled):
        legacy.return_value = [{"code": f"FC2-PPV-{5000000 + i}"} for i in range(100)]
        enabled.return_value = False
        self.assertEqual(len(await fc2.get_latest(max_results=200)), 100)
        enabled.return_value = True
        diagnostics = {}
        self.assertEqual(await fc2.get_latest(max_results=200, diagnostics=diagnostics), [])
        self.assertEqual(diagnostics, {"requested": 20, "returned": 0, "app": "session_expired", "legacy": False})
        legacy.assert_awaited_once_with(None, 100)
        browse.assert_called_once()

    @patch.object(javdb, "app_enabled", return_value=True)
    @patch.object(javdb_app, "fetch_latest")
    @patch.object(fc2, "_sukebei_enabled", return_value=True)
    @patch.object(fc2._sukebei, "fetch_fc2_latest", new_callable=AsyncMock)
    @patch.object(fc2, "_enrich_list_missav", new_callable=AsyncMock, side_effect=lambda items, _proxy: items)
    @patch.object(fc2, "_schedule_prewarm")
    async def test_fc2_app_short_page_skips_legacy_and_prewarm(
            self, _prewarm, _enrich, legacy, _legacy_enabled, latest, _enabled):
        latest.return_value = [{**MOVIE, "number": "FC2-1234567"}]
        legacy.return_value = [{"code": "FC2-PPV-1234567", "title": "Legacy title"},
                               {"code": "FC2-PPV-1234566", "title": "Supplement"}]
        rows = await fc2.get_latest(max_results=2)
        self.assertEqual([row["title"] for row in rows], [MOVIE["title"]])
        legacy.assert_not_awaited()
        _prewarm.assert_not_called()

    @patch.object(javdb, "app_enabled", return_value=True)
    @patch.object(javdb_app, "fetch_search")
    @patch.object(fc2, "fetch_detail", new_callable=AsyncMock, return_value=None)
    async def test_fc2_app_search_no_extra_detail_on_mismatch(self, legacy, search, _enabled):
        search.return_value = [{**MOVIE, "number": "FC2-1234567"}]
        rows = await fc2.search_list("FC2 PPV 1234567", "code", max_results=1, allow_app=True)
        self.assertEqual(rows[0]["code"], "FC2-PPV-1234567")
        search.assert_called_once_with("FC2-1234567", 1, zone="fc2")
        legacy.assert_not_awaited()
        self.assertEqual(await fc2.search_list("FC2-1234568", "code", max_results=1, allow_app=True), [])
        legacy.assert_not_awaited()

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
