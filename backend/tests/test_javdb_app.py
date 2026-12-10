import asyncio
import json
import subprocess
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


class JavdbAppTests(unittest.TestCase):
    @patch("javdb_app.shutil.which", return_value=None)
    def test_missing_cli(self, _which):
        self.assertEqual(javdb_app.check_app_api(), {"status": "cli_missing", "logged_in": False})

    @patch("javdb_app.shutil.which", return_value="javdb")
    @patch("javdb_app.subprocess.run", return_value=subprocess.CompletedProcess(
        args=[], returncode=1, stdout=b'{"error":"private diagnostic"}',
    ))
    def test_rejected_session_does_not_fetch_or_report_cli_errors(self, run, _which):
        self.assertEqual(javdb_app.check_app_api(), {"status": "auth_unavailable", "logged_in": False})
        self.assertEqual(run.call_count, 1)

    @patch("javdb_app.shutil.which", return_value="javdb")
    @patch("javdb_app.subprocess.run")
    def test_success_reports_only_status_count_and_time(self, run, _which):
        run.side_effect = [
            subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps({"ok": True, "username": "private-account"}).encode(),
            ),
            subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps({"movies": [{"title": "private title"}]}).encode(),
            ),
        ]
        result = javdb_app.check_app_api()
        self.assertEqual(set(result), {"status", "logged_in", "count", "elapsed_ms"})
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["count"], 1)
        self.assertEqual(run.call_args_list[0].args[0], ["javdb", "auth", "check", "--json"])
        self.assertEqual(run.call_args_list[1].args[0][-3:], ["--limit", "40", "--json"])
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    @patch("javdb_app.shutil.which", return_value="javdb")
    @patch("javdb_app._run_cli", return_value=b" \t21\taccount\thas_token=true\n")
    def test_only_default_logged_in_account_can_query(self, run, _which):
        self.assertEqual(javdb_app.fetch_latest(40), [])
        run.assert_called_once_with("javdb", "auth", "list", timeout=1)

    @patch("javdb_app._browse_recent")
    @patch("javdb_app.logged_in_cli", return_value="javdb")
    def test_latest_paginates_and_deduplicates_by_id(self, _login, browse):
        second = {**MOVIE, "id": "Example2", "number": "TEST-002"}
        browse.side_effect = [{"movies": [MOVIE]}, {"movies": [MOVIE, second]}]
        self.assertEqual(javdb_app.fetch_latest(2), [MOVIE, second])
        self.assertEqual([call.args[1:3] for call in browse.call_args_list], [(1, 2), (2, 2)])

    @patch("javdb_app._read_cli_json")
    @patch("javdb_app.logged_in_cli", return_value="javdb")
    def test_search_labels_only_unambiguous_zone_membership(self, _login, read_cli):
        second = {**MOVIE, "id": "Example2", "number": "TEST-002"}
        read_cli.side_effect = [
            {"movies": [dict(MOVIE), dict(second)]},
            {"movies": [MOVIE, second]},
            {"movies": [second]},
        ]
        rows = javdb_app.fetch_search("Example", 2)
        self.assertEqual(rows[0]["_verified_zone"], "censored")
        self.assertNotIn("_verified_zone", rows[1])
        self.assertEqual(read_cli.call_args_list[-1].args[-2:], ("--", "Example"))

    @patch("javdb_app._run_cli", return_value=b'{"movies":[]}')
    def test_search_json_flag_precedes_end_of_flags(self, run):
        javdb_app._read_cli_json("javdb", "search", "--", "Example")
        self.assertEqual(run.call_args.args, ("javdb", "search", "--json", "--", "Example"))

    @patch("javdb_app.logged_in_cli")
    def test_search_does_not_pass_urls_to_cli_reverse_image_search(self, login):
        self.assertEqual(javdb_app.fetch_search("https://example.test/image.jpg", 10), [])
        login.assert_not_called()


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
        row = await javdb.fetch_app_detail("https://javdb.com/v/Example1", "javdb")
        self.assertEqual(row["javdb_zone"], "uncensored")
        self.assertEqual(row["actors"], [{"name": "Example Actor", "avatar": image}])
        self.assertEqual(row["samples"], [image])
        self.assertEqual(row["description"], "Example overview")
        self.assertTrue(row["magnets"][0]["subtitle"])
        fetch.return_value["preview_images"] = []
        self.assertIsNone(await javdb.fetch_app_detail("https://javdb.com/v/Example1", "javdb"))
