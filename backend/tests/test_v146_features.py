import asyncio
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from io import BytesIO
from pathlib import Path
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import library
import actor_scraper
import emby
import qbittorrent
import transmission
import downloader
import main
import intake
import config_manager
import scrapers
from scrapers import _javu_base, _javbus_base, _fsgate, jav321, dmm, javdb
from config_manager import DEFAULT_CONFIG


class JavDbFlareSolverrTests(unittest.TestCase):
    def test_removed_publish_config_is_filtered_after_legacy_migration(self):
        saved = {
            "publish_work_dir": "/old/watch",
            "publish_archive_dir": "/old/archive",
            "publish_archive_mode": "copy",
            "publish_archive_by_month": False,
            "publish_scrape_enabled": False,
            "publish_archive_enabled": False,
            "mteam_api_key": "secret",
            "image_host": "imgbb",
        }
        current = {**DEFAULT_CONFIG,
                   **config_manager._without_removed_keys(saved)}
        migrated = config_manager._migrate_unify_archive(current, saved)
        self.assertEqual(migrated["scrape_watch_dir"], "/old/watch")
        self.assertEqual(migrated["scrape_output_dir"], "/old/archive")
        self.assertEqual(migrated["archive_mode"], "copy")
        self.assertFalse(migrated["archive_by_month"])
        self.assertFalse(migrated["scrape_meta_enabled"])
        self.assertFalse(migrated["archive_enabled"])
        for key in config_manager.REMOVED_CONFIG_KEYS:
            self.assertNotIn(key, migrated)

    def test_retired_jav321_is_removed_from_saved_source_lists(self):
        cleaned = config_manager._without_removed_keys({
            "sources": ["javbus", "jav321", "javdb"],
            "latest_sources": ["jav321", "javbus"],
        })
        self.assertEqual(cleaned["sources"], ["javbus", "javdb"])
        self.assertEqual(cleaned["latest_sources"], ["javbus"])
        only_retired = config_manager._without_removed_keys({"sources": ["jav321"]})
        self.assertEqual(only_retired["sources"], ["javbus", "javdb"])

    def test_jav321_is_allowed_only_as_detail_fallback(self):
        import scrapers
        detail = {
            "code": "CLOT-041", "source": "JAV321", "detail_loaded": True,
            "samples": ["https://img.jav321/sample-1.jpg"],
            "url": "https://www.jav321.com/search",
        }
        search_mock = mock.AsyncMock(return_value=([detail], "ok"))
        enrich_mock = mock.AsyncMock(return_value=[(detail, "ok")])
        with mock.patch.object(main, "load_config", return_value={"sources": ["javbus"]}), \
                mock.patch.object(scrapers, "search_source_status", search_mock), \
                mock.patch.object(main, "enrich", enrich_mock):
            result = asyncio.run(main.api_detail_resolve(main.ResolveDetailRequest(
                code="CLOT-041", source="jav321",
                url="https://www.jav321.com/search")))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["detail"]["samples"], ["https://img.jav321/sample-1.jpg"])
        search_mock.assert_not_awaited()
        enrich_mock.assert_awaited_once()

    def test_javbus_parses_samples_and_magnet_fragment(self):
        html = """
        <div id="sample-waterfall">
          <a href="/pics/sample/9635_1.jpg"><img src="/pics/thumb/9635_1.jpg"></a>
          <a href="https://img.test/9635_2.jpg"></a>
        </div>
        """
        samples = _javbus_base._parse_javbus_samples(
            _javbus_base.BeautifulSoup(html, "html.parser"), "https://www.javbus.com")
        self.assertEqual(samples, [
            "https://www.javbus.com/pics/sample/9635_1.jpg",
            "https://img.test/9635_2.jpg",
        ])
        magnets = _javbus_base._parse_javbus_magnets("""
          <tr><td><a href="magnet:?xt=urn:btih:ABC">SUN-067</a><b>高清</b></td>
              <td><a href="magnet:?xt=urn:btih:ABC">2.49GB</a></td>
              <td>2026-08-30</td></tr>
        """)
        self.assertEqual(magnets, [{
            "name": "SUN-067", "link": "magnet:?xt=urn:btih:ABC",
            "size": "2.49GB", "date": "2026-08-30", "hd": True,
            "subtitle": False,
        }])

    def test_pushed_intake_keeps_clicked_detail_artwork(self):
        original_file = intake._FILE
        with tempfile.TemporaryDirectory() as raw:
            intake._FILE = Path(raw) / "pushed_intake.json"
            try:
                intake.register("ABC123", {
                    "code": "CLOT-041", "title": "title", "detail_loaded": True,
                    "samples": ["https://img.jav321/sample-1.jpg"],
                    "source_urls": {"JAV321": "https://www.jav321.com/search"},
                    "magnets": [{"link": "magnet:?xt=urn:btih:ABC123"}],
                    "score_count": "100",
                }, False)
                saved = intake._load()["abc123"]
            finally:
                intake._FILE = original_file

        self.assertEqual(saved["samples"], ["https://img.jav321/sample-1.jpg"])
        self.assertEqual(saved["source_urls"]["JAV321"], "https://www.jav321.com/search")
        self.assertEqual(saved["score_count"], "100")

    def test_detail_enrichment_rejects_and_does_not_cache_wrong_code(self):
        wrong = {"code": "OAE-212", "source": "JavBus",
                 "samples": ["https://img/oae-212.jpg"]}
        with mock.patch.object(scrapers._detailcache, "get", return_value=None), \
                mock.patch.object(scrapers._detailcache, "put") as cache_put, \
                mock.patch.object(scrapers.javbus, "fetch_detail",
                                  mock.AsyncMock(return_value=wrong)):
            result = asyncio.run(scrapers.enrich([
                {"url": "https://www.javbus.com/SSIS-484",
                 "source": "javbus", "code": "SSIS-484"}],
                concurrency=1, per_timeout=1, with_status=True))
        self.assertEqual(result, [(None, "mismatch")])
        cache_put.assert_not_called()

    def test_merged_cover_candidate_recovers_when_primary_url_fails(self):
        def jpeg(width, height):
            buf = BytesIO()
            Image.new("RGB", (width, height), "red").save(buf, format="JPEG")
            return buf.getvalue()

        movie = {"code": "NCG-011", "cover": "https://primary/broken.jpg",
                 "source": "JavBus", "samples": [], "cover_candidates": [
                     {"url": "https://primary/broken.jpg", "source": "JavBus"},
                     {"url": "https://javdb/valid.jpg", "source": "JavDB"},
                 ]}

        async def fetch(url, _proxy):
            return None if "broken" in url else jpeg(1200, 800)

        with mock.patch.object(library, "_fetch_cover", side_effect=fetch), \
                mock.patch.object(library, "search_source_status",
                                  mock.AsyncMock()) as search_mock:
            result = asyncio.run(library._ensure_downloadable_cover(
                movie, "NCG-011", {"sources": ["javbus", "javdb"]}, None))
        self.assertEqual(result, jpeg(1200, 800))
        self.assertEqual(movie["cover"], "https://javdb/valid.jpg")
        self.assertEqual(movie["poster_source"], "javdb")
        search_mock.assert_not_awaited()

    def test_expired_cover_is_repaired_from_enabled_javdb(self):
        buf = BytesIO()
        Image.new("RGB", (800, 1200), "blue").save(buf, format="JPEG")
        valid_jpeg = buf.getvalue()
        searched = []

        async def fake_fetch(url, _proxy):
            return valid_jpeg if "jdbstatic" in url else None

        async def fake_search(code, mode, source, **_kwargs):
            searched.append(source)
            if source == "javdb":
                return ([{"code": code, "source": "JavDB",
                          "url": "https://javdb.com/v/iesp189",
                          "cover": "https://c0.jdbstatic.com/covers/ie/iesp189.jpg"}], "ok")
            return ([], "empty")

        movie = {"code": "IESP-189", "source": "JAV321",
                 "cover": "http://expired.cloudfront.example/cover.jpg",
                 "samples": []}
        with mock.patch.object(library, "_fetch_cover", side_effect=fake_fetch), \
                mock.patch.object(library, "search_source_status", side_effect=fake_search):
            data = asyncio.run(library._ensure_downloadable_cover(
                movie, "IESP-189", {"sources": ["javbus", "javdb"]}, None))

        self.assertEqual(data, valid_jpeg)
        self.assertEqual(searched[0], "javdb")
        self.assertEqual(movie["poster_source"], "javdb")
        self.assertIn("jdbstatic.com/covers/", movie["cover"])

    def test_jav321_placeholder_title_is_repaired_before_translation(self):
        searched = []

        async def fake_search(code, mode, source, **_kwargs):
            searched.append(source)
            if source == "javdb":
                return ([{"code": code, "source": "JavDB",
                          "url": "https://javdb.com/v/sddm934",
                          "title": "SDDM-934 痴女アクメ地獄",
                          "release_date": "2006-08-17"}], "ok")
            return ([], "empty")

        movie = {"code": "SDDM-934", "source": "JAV321",
                 "title": "JAV321 dmm", "description": ""}
        with mock.patch.object(library, "search_source_status", side_effect=fake_search):
            result = asyncio.run(library._repair_placeholder_metadata(
                movie, "SDDM-934", {"sources": ["javbus", "javdb"]}, None))

        self.assertEqual(searched[0], "javdb")
        self.assertEqual(result["title"], "SDDM-934 痴女アクメ地獄")
        self.assertTrue(library._has_jp(
            library._strip_code_prefix(result["title"], "SDDM-934")))
        self.assertFalse(library._is_placeholder_title(
            "SDDM-934 Beautiful Teacher", "SDDM-934"))

    def test_downloader_completion_requires_whole_torrent_state(self):
        self.assertFalse(downloader.is_download_complete(
            {"downloader_type": "qb"},
            {"state": "downloading", "progress": 1.0}))
        self.assertTrue(downloader.is_download_complete(
            {"downloader_type": "qb"},
            {"state": "stalledUP", "progress": 1.0}))
        self.assertFalse(downloader.is_download_complete(
            {"downloader_type": "transmission"},
            {"state": 4, "progress": 1.0}))
        self.assertTrue(downloader.is_download_complete(
            {"downloader_type": "transmission"},
            {"state": 6, "progress": 0.35}))

    def test_ambiguous_downloader_file_match_is_never_treated_as_complete(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw)
            video = watch / "unknown" / "video.mp4"
            video.parent.mkdir()
            video.write_bytes(b"data")
            tasks = [
                {"name": "first", "files": ["video.mp4"], "completed": True},
                {"name": "second", "files": ["video.mp4"], "completed": True},
            ]
            task = library._match_downloader_torrent(video, watch, tasks)
            self.assertIsNotNone(task)
            self.assertTrue(task.get("ambiguous"))
            state, _ = library._file_download_state(video, watch, tasks)
            self.assertEqual(state, "downloading")

    def test_intake_does_not_delete_torrent_on_progress_only(self):
        original_file = intake._FILE
        with tempfile.TemporaryDirectory() as raw:
            intake._FILE = Path(raw) / "pushed_intake.json"
            try:
                intake.register("ABC123", {"code": "ABC-123"}, True)
                incomplete = {
                    "hash": "abc123", "name": "ABC-123",
                    "content_path": "", "progress": 1.0,
                    "state": "downloading", "completed": False,
                }
                with mock.patch.object(downloader, "list_torrents",
                                        new=mock.AsyncMock(return_value=[incomplete])), \
                     mock.patch.object(downloader, "delete_torrents",
                                        new=mock.AsyncMock()) as delete:
                    asyncio.run(intake.poll({"downloader_type": "qb",
                                             "magnet_delete_completed": True}))
                    delete.assert_not_awaited()
            finally:
                intake._FILE = original_file

    def test_scrape_artwork_reuses_detail_image_cache_bytes(self):
        cached = mock.AsyncMock(return_value=(b"cached-image", "image/jpeg"))
        with mock.patch.object(main, "fetch_image_cached", cached):
            data = asyncio.run(library._fetch_cover(
                "https://img.jav321/sample-1.jpg", None))
        self.assertEqual(data, b"cached-image")
        cached.assert_awaited_once_with("https://img.jav321/sample-1.jpg")

    def test_image_cache_rejects_html_challenge_and_accepts_raster_signatures(self):
        self.assertFalse(main._valid_image_bytes(
            b"<!doctype html><title>Just a moment...</title>"))
        self.assertTrue(main._valid_image_bytes(
            b"\xff\xd8\xff\xe0" + b"\x00" * 20))
        self.assertTrue(main._valid_image_bytes(
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 20))

    def test_disk_image_cache_removes_historical_invalid_entry(self):
        original_dir = main._IMG_DISK_DIR
        original_enabled = main._IMG_DISK_ENABLED
        with tempfile.TemporaryDirectory() as raw:
            main._IMG_DISK_DIR = Path(raw)
            main._IMG_DISK_ENABLED = True
            url = "https://cdn.example/cover.jpg"
            bad = main._img_disk_path(url, "image/jpeg")
            bad.write_bytes(b"<html>challenge</html>")
            try:
                self.assertIsNone(main._img_disk_get_sync(url))
                self.assertFalse(bad.exists())
            finally:
                main._IMG_DISK_DIR = original_dir
                main._IMG_DISK_ENABLED = original_enabled

    def test_frontend_cover_failure_retries_before_placeholder(self):
        html = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn("function coverCandidateUrls(m)", html)
        self.assertIn("function retryCover(img, idx, detailView)", html)
        self.assertIn("pos < urls.length", html)

    def test_frontend_detail_failures_remain_retryable(self):
        html = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn("/api/details/resolve", html)
        self.assertIn("sources.push('javbus')", html)
        self.assertIn("sources.push('jav321')", html)
        self.assertIn("(!m.samples || !m.samples.length) && !state.jav321", html)
        self.assertNotIn("return ['javdb'].filter", html)
        self.assertNotIn("m._javdb_extra_loaded = true", html)
        self.assertNotIn("idxs.forEach(i => { if (currentResults[i]) currentResults[i].detail_loaded = true; })", html)

    def test_javbus_remains_primary_and_all_cover_candidates_are_retained(self):
        import scrapers
        merged = scrapers._merge_lists([
            ("javdb", [{"code": "CLOT-041", "title": "JavDB title",
                        "cover": "https://javdb/cover.jpg", "source": "JavDB",
                        "url": "https://javdb/item"}]),
            ("javbus", [{"code": "CLOT-041", "title": "JavBus title",
                         "cover": "https://javbus/cover.jpg", "source": "JavBus",
                         "url": "https://javbus/item"}]),
        ])
        self.assertEqual(merged[0]["source"], "JavBus")
        self.assertEqual(merged[0]["cover"], "https://javbus/cover.jpg")
        self.assertEqual([c["url"] for c in merged[0]["cover_candidates"]],
                         ["https://javbus/cover.jpg", "https://javdb/cover.jpg"])
        self.assertEqual(merged[0]["source_urls"]["JavDB"], "https://javdb/item")
        self.assertNotIn("jav321", scrapers.SOURCE_MODULES)

    def test_javdb_artwork_lookup_gets_slow_source_timeout_budget(self):
        import scrapers
        observed = []

        async def fake_search(*_args, **_kwargs):
            return [], "ok"

        async def fake_wait_for(coro, timeout):
            observed.append(timeout)
            return await coro

        with mock.patch.object(scrapers.javdb, "search_list_status", fake_search), \
                mock.patch.object(scrapers.asyncio, "wait_for", fake_wait_for):
            rows, status = asyncio.run(scrapers.search_source_status(
                "CLOT-041", "code", "javdb", max_results=3))

        self.assertEqual((rows, status), ([], "ok"))
        self.assertEqual(observed, [scrapers._PER_SOURCE_TIMEOUT_DETAIL])
        self.assertGreater(observed[0], 40)

    def test_authenticated_proxy_uses_flaresolverr_session(self):
        calls = []

        class Response:
            status_code = 200
            def __init__(self, payload): self.payload = payload
            def json(self): return self.payload

        class Client:
            def __init__(self, **_kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *_args): return False
            async def post(self, _url, json):
                calls.append(json)
                if json["cmd"] == "request.get":
                    return Response({"status": "ok", "solution": {
                        "status": 200, "response": "<html>ok</html>"}})
                return Response({"status": "ok", "session": json.get("session")})

        with mock.patch.object(_fsgate.httpx, "AsyncClient", Client):
            html, status, error, connected, healthy = asyncio.run(
                _fsgate._request_one(
                    "http://fs:8191", "https://javdb.com",
                    "http://user:pass@proxy:7890", None, 40000, 70))

        self.assertEqual((status, error, connected, healthy), (200, "", True, True))
        self.assertIn("ok", html)
        self.assertEqual([call["cmd"] for call in calls],
                         ["sessions.create", "request.get", "sessions.destroy"])
        self.assertEqual(calls[0]["proxy"], {
            "url": "http://proxy:7890", "username": "user", "password": "pass"})
        self.assertNotIn("proxy", calls[1])
        self.assertEqual(calls[1]["session"], calls[0]["session"])

    def test_javdb_current_preview_markup_returns_all_original_images(self):
        html = """
        <html><title>ABC-123</title><h2 class="title"><strong>ABC-123 title</strong></h2>
        <a data-fancybox="gallery" href="https://img.test/sample-1.jpg">
          <img data-src="https://img.test/thumb-1.jpg"></a>
        <a data-fancybox="preview-gallery" href="/samples/sample-2.webp">
          <picture><source srcset="/thumb-2.webp 1x, /thumb-2@2x.webp 2x"></picture></a>
        <a data-fancybox="gallery" href="https://img.test/sample-1.jpg"></a>
        </html>
        """
        detail = javdb._parse_detail(html, "https://javdb.com/v/abc")
        self.assertEqual(detail["samples"], [
            "https://img.test/sample-1.jpg",
            "https://javdb.com/samples/sample-2.webp",
        ])

    def test_browser_session_cookies_are_not_forwarded_to_flaresolverr(self):
        calls = []

        async def fake_fetch(url, flaresolverr_url, proxy, cookies=None, priority=0):
            calls.append({"url": url, "proxy": proxy, "cookies": cookies})
            return "<html><title>JavDB</title></html>", 200, ""

        opts = {
            "flaresolverr_url": "http://flaresolverr:8191",
            "flaresolverr_use_proxy": True,
            "cookie": "cf_clearance=secret; _jdb_session=session; custom=value",
        }
        with mock.patch.object(javdb, "_fetch_via_flaresolverr", fake_fetch):
            html, status, error = asyncio.run(javdb._fetch_html(
                "https://javdb.com/censored", "http://proxy:7890", opts))

        self.assertEqual(status, 200)
        self.assertEqual(error, "")
        self.assertIn("JavDB", html)
        self.assertEqual(calls[0]["cookies"], javdb.BASE_COOKIES)
        self.assertNotIn("cf_clearance", calls[0]["cookies"])
        self.assertNotIn("_jdb_session", calls[0]["cookies"])


class VideoClassificationTests(unittest.TestCase):
    def test_emby_name_key_normalizes_japanese_width_and_hidden_marks(self):
        expected = emby._name_key("チーチー")
        self.assertEqual(emby._name_key("ﾁｰﾁｰ"), expected)
        self.assertEqual(emby._name_key("チ\u200bーチー"), expected)

    def test_emby_primary_verification_requires_image_tag_change(self):
        class Response:
            def raise_for_status(self):
                pass

            def json(self):
                return [{"ImageType": "Primary", "ImageTag": "same-tag"}]

        class Client:
            async def get(self, *_args, **_kwargs):
                return Response()

        unchanged = asyncio.run(emby._verify_primary(
            Client(), "http://emby", {}, "person", "same-tag"))
        changed = asyncio.run(emby._verify_primary(
            Client(), "http://emby", {}, "person", "old-tag"))
        self.assertEqual(unchanged, (False, "same-tag"))
        self.assertEqual(changed, (True, "same-tag"))

    def test_emby_movie_people_matches_half_width_katakana(self):
        class Response:
            def __init__(self, status=200, payload=None):
                self.status_code = status
                self._payload = payload

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

            def json(self):
                return self._payload

        class Client:
            uploads = []

            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            async def post(self, url, **kwargs):
                if url.endswith("/Library/Media/Updated"):
                    return Response(204)
                if "/Images/Primary" in url:
                    Client.uploads.append(url)
                    return Response(204)
                raise AssertionError(url)

            async def get(self, url, **kwargs):
                if url.endswith("/Items"):
                    return Response(200, {"Items": [{
                        "Id": "movie", "People": [
                            {"Name": "ﾁｰﾁｰ", "Id": "katakana-person"}
                        ]
                    }]})
                if url.endswith("/Images"):
                    return Response(200, [{"ImageType": "Primary"}])
                raise AssertionError(url)

        original_client = emby.httpx.AsyncClient
        emby.httpx.AsyncClient = Client
        try:
            result = asyncio.run(emby.sync_person_images(
                "http://emby:8096", "admin-key",
                [{"name": "チーチー", "image": b"local-image"}],
                media_paths=["/media/ABC-123"], poll_delays=()))
        finally:
            emby.httpx.AsyncClient = original_client
        self.assertTrue(result["results"][0]["updated"])
        self.assertEqual(Client.uploads, [
            "http://emby:8096/Items/katakana-person/Images/Primary"])

    def test_emby_batch_notifies_only_current_media_and_verifies_people(self):
        class Response:
            def __init__(self, status=200, payload=None):
                self.status_code = status
                self._payload = payload

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

            def json(self):
                return self._payload

        class Client:
            media_updates = []
            uploads = []

            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            async def post(self, url, **kwargs):
                if url.endswith("/Library/Media/Updated"):
                    Client.media_updates.append(kwargs.get("json"))
                    return Response(204)
                if "/Images/Primary" in url:
                    Client.uploads.append((url, kwargs.get("content")))
                    return Response(204)
                raise AssertionError(url)

            async def get(self, url, **kwargs):
                if url.endswith("/Items"):
                    return Response(200, {"Items": [{
                        "Id": "movie", "People": [
                            {"Name": "Actor A", "Id": "id-Actor A"},
                            {"Name": "Actor B", "Id": "id-Actor B"},
                        ]
                    }]})
                if url.endswith("/Images"):
                    return Response(200, [{"ImageType": "Primary"}])
                raise AssertionError(url)

        original_client = emby.httpx.AsyncClient
        original_sleep = emby.asyncio.sleep

        async def no_sleep(_seconds):
            return None

        emby.httpx.AsyncClient = Client
        emby.asyncio.sleep = no_sleep
        try:
            result = asyncio.run(emby.sync_person_images(
                "http://emby:8096", "admin-key", [
                    {"name": "Actor A", "image": b"image-a"},
                    {"name": "Actor B", "image": b"image-b"},
                ], media_paths=["/media/202608/SAN-475", "/media/202608/SAN-475/SAN-475.mp4",
                                "/media/202608/SAN-475/SAN-475.nfo"],
                poll_delays=(0,)))
        finally:
            emby.httpx.AsyncClient = original_client
            emby.asyncio.sleep = original_sleep
        self.assertTrue(result["media_update_triggered"])
        self.assertEqual(Client.media_updates, [{"Updates": [
            {"Path": "/media/202608/SAN-475", "UpdateType": "Created"},
            {"Path": "/media/202608/SAN-475/SAN-475.mp4", "UpdateType": "Created"},
        ]}])
        self.assertEqual(len(Client.uploads), 2)
        self.assertEqual(Client.uploads[0][1], b"aW1hZ2UtYQ==")
        self.assertEqual(Client.uploads[1][1], b"aW1hZ2UtYg==")
        self.assertTrue(all(item["updated"] for item in result["results"]))

    def test_emby_delayed_retry_uses_one_movie_lookup_without_renotifying(self):
        class Response:
            def __init__(self, status=200, payload=None):
                self.status_code = status
                self._payload = payload

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

            def json(self):
                return self._payload

        class Client:
            item_queries = 0
            notifications = 0

            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            async def post(self, url, **_kwargs):
                if url.endswith("/Library/Media/Updated"):
                    Client.notifications += 1
                    return Response(204)
                if url.endswith("/Images/Primary"):
                    return Response(204)
                raise AssertionError(url)

            async def get(self, url, **kwargs):
                if url.endswith("/Items"):
                    Client.item_queries += 1
                    path = kwargs["params"].get("Path", "")
                    return Response(200, {"Items": [{
                        "Id": "movie", "Path": path,
                        "People": [{"Name": "工藤ゆり", "Id": "person"}],
                    }]})
                if url.endswith("/Images"):
                    return Response(200, [{"ImageType": "Primary"}])
                raise AssertionError(url)

        original_client = emby.httpx.AsyncClient
        emby.httpx.AsyncClient = Client
        try:
            result = asyncio.run(emby.sync_person_images(
                "http://emby:8096", "admin-key",
                [{"name": "工藤ゆり", "image": b"local-image"}],
                media_paths=["/data/av/jp/202608/ECB-170",
                             "/data/av/jp/202608/ECB-170/ECB-170.mp4",
                             "/data/av/jp/202608/ECB-170/ECB-170.nfo"],
                poll_delays=(), notify_media=False))
        finally:
            emby.httpx.AsyncClient = original_client
        self.assertTrue(result["results"][0]["updated"])
        self.assertEqual(Client.item_queries, 1)
        self.assertEqual(Client.notifications, 0)

    def test_emby_finds_person_id_from_current_movie_people(self):
        class Response:
            status_code = 200

            def __init__(self, payload):
                self._payload = payload

            def raise_for_status(self):
                pass

            def json(self):
                return self._payload

        class Client:
            async def get(self, url, **kwargs):
                self.path = kwargs["params"]["Path"]
                return Response({"Items": [{
                    "Id": "movie-id", "People": [
                        {"Name": "逢沢みゆ", "Id": "person-id", "Type": "Actor"}
                    ]
                }]})

        client = Client()
        result = asyncio.run(emby._find_people_from_media(
            client, "http://emby", {}, ["逢沢みゆ"],
            ["/media/NACT-163", "/media/NACT-163/NACT-163.mp4"]))
        self.assertEqual(result["逢沢みゆ"]["Id"], "person-id")
        self.assertEqual(client.path, "/media/NACT-163/NACT-163.mp4")

    def test_emby_polls_current_movie_people_until_relationship_exists(self):
        class Response:
            def __init__(self, status=200, payload=None):
                self.status_code = status
                self._payload = payload

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

            def json(self):
                return self._payload

        class Client:
            path_queries = 0
            uploads = []

            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            async def post(self, url, **kwargs):
                if url.endswith("/Library/Media/Updated"):
                    return Response(204)
                if url.endswith("/Images/Primary"):
                    Client.uploads.append(url)
                    return Response(204)
                raise AssertionError(url)

            async def get(self, url, **kwargs):
                params = kwargs.get("params", {})
                if url.endswith("/Persons") and "SearchTerm" in params:
                    return Response(200, {"Items": []})
                if url.endswith("/Items") and "Path" in params:
                    Client.path_queries += 1
                    if Client.path_queries >= 4 and params["Path"].endswith(".mp4"):
                        return Response(200, {"Items": [{
                            "Id": "movie-id", "Path": params["Path"], "People": [
                                {"Name": "工藤ゆり", "Id": "person-id", "Type": "Actor"}
                            ]
                        }]})
                    return Response(200, {"Items": []})
                if url.endswith("/Items"):
                    return Response(200, {"Items": []})
                if url.endswith("/Images"):
                    return Response(200, [{"ImageType": "Primary"}])
                raise AssertionError((url, params))

        original_client = emby.httpx.AsyncClient
        emby.httpx.AsyncClient = Client
        try:
            result = asyncio.run(emby.sync_person_images(
                "http://emby:8096", "admin-key",
                [{"name": "工藤ゆり", "image": b"local-image"}],
                media_paths=["/data/av/jp/202608/ECB-170",
                             "/data/av/jp/202608/ECB-170/ECB-170.mp4"],
                poll_delays=(0, 0)))
        finally:
            emby.httpx.AsyncClient = original_client
        self.assertTrue(result["results"][0]["updated"])
        self.assertFalse(result["retryable"])
        self.assertEqual(Client.uploads, [
            "http://emby:8096/Items/person-id/Images/Primary"])

    def test_emby_movie_code_fallback_handles_normalized_server_path(self):
        class Response:
            status_code = 200

            def __init__(self, payload):
                self._payload = payload

            def raise_for_status(self):
                pass

            def json(self):
                return self._payload

        class Client:
            async def get(self, _url, **kwargs):
                params = kwargs.get("params", {})
                if "Path" in params:
                    return Response({"Items": []})
                self.term = params.get("SearchTerm")
                return Response({"Items": [{
                    "Id": "movie-id", "Name": "ECB-170",
                    "Path": "/normalized/library/ECB-170/ECB-170.mp4",
                    "People": [{"Name": "虹村ゆみ", "Id": "person-id"}],
                }]})

        client = Client()
        found, state = asyncio.run(emby._find_people_from_media_state(
            client, "http://emby", {}, ["虹村ゆみ"],
            ["/data/av/jp/202608/ECB-170/ECB-170.mp4"]))
        self.assertEqual(client.term, "ECB-170")
        self.assertEqual(found["虹村ゆみ"]["Id"], "person-id")
        self.assertTrue(state["media_found"])
        self.assertTrue(state["people_loaded"])

    def test_emby_pending_retry_survives_and_is_removed_after_success(self):
        original_sync = actor_scraper.sync_emby_folder
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            folder = root / "archive" / "ECB-170"
            folder.mkdir(parents=True)
            config = {"actor_scrape_cache_dir": str(root / "cache"),
                      "emby_actor_sync_enabled": True}
            asyncio.run(actor_scraper._queue_emby_pending(
                folder, "ECB-170", config, ["工藤ゆり", "虹村ゆみ"]))
            pending = actor_scraper._load_emby_pending(config)
            task = pending[str(folder.resolve())]
            task["next_attempt"] = 0
            actor_scraper._save_emby_pending(config, pending)

            async def fake_sync(current, _config, code="", actors=None, queue_retry=True,
                                notify_media=True, poll_delays=None):
                self.assertEqual(current, folder)
                self.assertEqual(code, "ECB-170")
                self.assertFalse(queue_retry)
                self.assertFalse(notify_media)
                self.assertEqual(poll_delays, ())
                return {"emby_updated": 2, "retryable": False, "message": "ok"}

            actor_scraper.sync_emby_folder = fake_sync
            try:
                result = asyncio.run(actor_scraper.run_emby_pending_once(config))
            finally:
                actor_scraper.sync_emby_folder = original_sync
            remaining = actor_scraper._load_emby_pending(config)
        self.assertEqual(result["emby_updated"], 2)
        self.assertEqual(remaining, {})

    def test_actor_nfo_is_written_before_emby_media_notification(self):
        original_sync = actor_scraper.emby.sync_person_images

        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw)
            nfo = folder / "ABC-123.nfo"
            nfo.write_text("<movie><uniqueid>ABC-123</uniqueid></movie>", encoding="utf-8")
            tree = actor_scraper.ET.parse(nfo)
            actor_dir = folder / "actors"
            actor_dir.mkdir()
            (actor_dir / "Actor A.jpg").write_bytes(b"x" * 2048)

            async def fake_sync(_url, _key, portraits, media_paths=None):
                current = nfo.read_text(encoding="utf-8")
                self.assertIn("Actor A", current)
                self.assertEqual([item["name"] for item in portraits], ["Actor A"])
                self.assertEqual(portraits[0]["image"], b"x" * 2048)
                self.assertIn(str(folder.resolve()), media_paths)
                return {"media_update_triggered": True, "results": [
                    {"name": "Actor A", "updated": True, "message": "ok"}]}

            actor_scraper.emby.sync_person_images = fake_sync
            try:
                result = asyncio.run(actor_scraper.process_movie(
                    folder, [{"name": "Actor A", "avatar": "https://img/a.jpg"}], "ABC-123",
                    {"actor_scrape_sources": ["javbus"],
                     "actor_scrape_lookup_by_code": False,
                     "actor_scrape_write_nfo": True,
                     "scrape_actor_thumb_in_nfo": True,
                     "actor_scrape_cache_dir": str(folder / "cache"),
                     "emby_actor_sync_enabled": True,
                     "emby_url": "http://emby:8096", "emby_api_key": "key"},
                    nfo, tree))
            finally:
                actor_scraper.emby.sync_person_images = original_sync
        self.assertEqual(result["emby_updated"], 1)

    def test_actor_portrait_sync_without_visible_movie_actors_folder(self):
        original_download = actor_scraper._download
        original_sync = actor_scraper.emby.sync_person_images
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            folder = root / "archive" / "ABC-123"
            cache = root / "cache"
            folder.mkdir(parents=True)
            nfo = folder / "ABC-123.nfo"
            nfo.write_text("<movie><uniqueid>ABC-123</uniqueid></movie>", encoding="utf-8")
            tree = actor_scraper.ET.parse(nfo)

            async def fake_download(_url, _proxy, with_status=False):
                value = b"local-portrait" * 200
                return (value, "ok") if with_status else value

            async def fake_sync(_url, _key, portraits, **_kwargs):
                self.assertEqual(portraits[0]["image"], b"local-portrait" * 200)
                return {"results": [{"name": "Actor A", "updated": True,
                                     "message": "ok"}], "retryable": False}

            config = {
                "scrape_actor_images_in_movie_dir": False,
                "actor_scrape_cache_dir": str(cache),
                "actor_scrape_sources": ["javbus"],
                "actor_scrape_lookup_by_code": False,
                "actor_scrape_write_nfo": True,
                "emby_actor_sync_enabled": True,
                "emby_url": "http://emby:8096", "emby_api_key": "key",
            }
            actor_scraper._download = fake_download
            actor_scraper.emby.sync_person_images = fake_sync
            try:
                result = asyncio.run(actor_scraper.process_movie(
                    folder, [{"name": "Actor A", "avatar": "https://img/a.jpg"}],
                    "ABC-123", config, nfo, tree))
            finally:
                actor_scraper._download = original_download
                actor_scraper.emby.sync_person_images = original_sync

            self.assertEqual(result["emby_updated"], 1)
            self.assertFalse((folder / "actors").exists())
            self.assertTrue((cache / "Actor A" / "portrait.jpg").exists())
            self.assertFalse((cache / "movie-staging").exists())

    def test_actor_folder_setting_defaults_to_compatible_visible_storage(self):
        self.assertTrue(DEFAULT_CONFIG["scrape_actor_images_in_movie_dir"])
        frontend = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn('id="cfgActorImagesInMovieDir" checked', frontend)
        self.assertIn("scrape_actor_images_in_movie_dir: document.getElementById", frontend)

    def test_hidden_actor_storage_survives_retry_and_rehydrates_from_global_cache(self):
        original_sync = actor_scraper.emby.sync_person_images
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            folder, cache = root / "movie", root / "cache"
            folder.mkdir()
            portrait = cache / "Actor A" / "portrait.jpg"
            portrait.parent.mkdir(parents=True)
            portrait.write_bytes(b"cached-portrait" * 200)
            config = {"scrape_actor_images_in_movie_dir": False,
                      "actor_scrape_cache_dir": str(cache),
                      "emby_actor_sync_enabled": True,
                      "emby_url": "http://emby", "emby_api_key": "key"}
            calls = 0

            async def fake_sync(_url, _key, portraits, **_kwargs):
                nonlocal calls
                calls += 1
                self.assertEqual(portraits[0]["image"], b"cached-portrait" * 200)
                if calls == 1:
                    return {"results": [{"name": "Actor A", "updated": False,
                                         "message": "pending"}], "retryable": True,
                            "pending_names": ["Actor A"]}
                return {"results": [{"name": "Actor A", "updated": True,
                                     "message": "ok"}], "retryable": False}

            actor_scraper.emby.sync_person_images = fake_sync
            try:
                first = asyncio.run(actor_scraper.sync_emby_folder(
                    folder, config, "ABC-123", [{"name": "Actor A"}]))
                staging = actor_scraper._movie_portrait_dir(folder, config)
                self.assertTrue((staging / "Actor A.jpg").exists())
                shutil.rmtree(staging.parent)
                second = asyncio.run(actor_scraper.sync_emby_folder(
                    folder, config, "ABC-123", [{"name": "Actor A"}]))
            finally:
                actor_scraper.emby.sync_person_images = original_sync

            self.assertTrue(first["retryable"])
            self.assertEqual(second["emby_updated"], 1)
            self.assertFalse((folder / "actors").exists())
            self.assertFalse((cache / "movie-staging").exists())

    def test_archive_can_omit_actor_folder(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source, output = root / "source", root / "output"
            source.mkdir()
            video = source / "ABC-123.mp4"
            video.write_bytes(b"video")
            actors = source / "actors"
            actors.mkdir()
            (actors / "Actor A.jpg").write_bytes(b"portrait")
            result = library._archive_file(
                video, str(output), "ABC-123", mode="copy", rename=False,
                by_month=False, keep_actor_images=False)
            self.assertTrue(result["archived"])
            self.assertFalse((output / "ABC-123" / "actors").exists())
            self.assertTrue((actors / "Actor A.jpg").exists())

    def test_forced_actor_rescan_requeries_code_and_replaces_wrong_portrait(self):
        original_lookup = actor_scraper._actors_by_code
        original_download = actor_scraper._download
        downloaded = []
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            folder, cache = root / "movie", root / "cache"
            folder.mkdir()
            actors_dir = folder / "actors"
            actors_dir.mkdir()
            (actors_dir / "Actor A.jpg").write_bytes(b"wrong" * 500)
            cached = cache / "Actor A"
            cached.mkdir(parents=True)
            (cached / "portrait.jpg").write_bytes(b"wrong" * 500)
            (cached / "metadata.json").write_text(
                '{"url":"https://wrong.test/a.jpg"}', encoding="utf-8")
            nfo = folder / "ABC-123.nfo"
            nfo.write_text(
                "<movie><uniqueid>ABC-123</uniqueid><actor><name>Actor A</name>"
                "<thumb>https://wrong.test/a.jpg</thumb></actor></movie>", encoding="utf-8")

            async def fake_lookup(code, sources, _proxy, wanted=None):
                self.assertEqual(code, "ABC-123")
                self.assertEqual(sources, ["javbus"])
                self.assertEqual(wanted, ["Actor A"])
                return [{"name": "Actor A", "avatar": "https://correct.test/a.jpg"}]

            async def fake_download(url, _proxy, with_status=False):
                downloaded.append(url)
                image = b"correct" * 500
                return (image, "ok") if with_status else image

            actor_scraper._actors_by_code = fake_lookup
            actor_scraper._download = fake_download
            try:
                result = asyncio.run(actor_scraper.process_nfo(
                    nfo, {"actor_scrape_cache_dir": str(cache),
                          "actor_scrape_sources": ["javbus"],
                          "actor_scrape_write_nfo": True,
                          "scrape_actor_thumb_in_nfo": True},
                    overwrite=True, sync_emby=False))
            finally:
                actor_scraper._actors_by_code = original_lookup
                actor_scraper._download = original_download

            self.assertEqual(result["saved"], 1)
            self.assertEqual(downloaded, ["https://correct.test/a.jpg"])
            self.assertEqual((actors_dir / "Actor A.jpg").read_bytes(), b"correct" * 500)
            self.assertEqual((cached / "portrait.jpg").read_bytes(), b"correct" * 500)
            written = nfo.read_text(encoding="utf-8")
            self.assertIn("https://correct.test/a.jpg", written)
            self.assertNotIn("https://wrong.test/a.jpg", written)

    def test_forced_actor_rescan_button_describes_full_directory_refresh(self):
        frontend = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn("强制重扫设定目录", frontend)
        self.assertIn("忽略旧头像 URL 和缓存", frontend)
        self.assertIn("JSON.stringify({root, overwrite: !!overwrite})", frontend)

    def test_manual_library_scan_clears_old_recent_rows(self):
        previous_recent = library._monitor_state["recent"]
        previous_total = library._monitor_state["processed_total"]
        previous_processed = set(library._processed)
        library._monitor_state["recent"] = [{"file": "deleted-old-file.mp4"}]
        library._monitor_state["processed_total"] = 9
        library._processed.add("deleted-old-file.mp4")
        try:
            with mock.patch.object(library, "_scan_once", mock.AsyncMock(return_value=0)):
                result = asyncio.run(library._scan_serialized({}, reset_recent=True))
            self.assertEqual(result, 0)
            self.assertEqual(library._monitor_state["recent"], [])
            self.assertEqual(library._monitor_state["processed_total"], 0)
            self.assertEqual(library._processed, set())
        finally:
            library._monitor_state["recent"] = previous_recent
            library._monitor_state["processed_total"] = previous_total
            library._processed.clear()
            library._processed.update(previous_processed)

    def test_manual_scan_uses_saved_paths_and_reports_them(self):
        with tempfile.TemporaryDirectory() as raw:
            config = {"scrape_watch_dir": raw, "scrape_output_dir": str(Path(raw) / "output")}
            with mock.patch.object(library, "load_config", return_value=config), \
                    mock.patch.object(library, "_scan_serialized",
                                      mock.AsyncMock(return_value=0)) as scan:
                result = asyncio.run(library.api_run_once())
            scan.assert_awaited_once_with(config, reset_recent=True)
            self.assertEqual(result["watch_dir"], raw)
            self.assertEqual(result["output_dir"], str(Path(raw) / "output"))

    def test_manual_scan_button_saves_settings_before_request(self):
        frontend = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(
            encoding="utf-8")
        function = frontend[frontend.index("async function runScrapeOnce()"):
                            frontend.index("async function syncArchiveSidecars()")]
        self.assertLess(function.index("await saveSettings(false)"),
                        function.index("/api/library/scrape/run-once"))
        self.assertGreater(function.rindex("/api/library/scrape/monitor/refresh"),
                           function.index("/api/library/scrape/run-once"))
        self.assertIn("保存设置并立即扫描", frontend)
        self.assertIn("data.directory_pairs", function)
        self.assertIn("扫描目录：${paths || data.watch_dir", function)

    def test_settings_uses_full_page_navigation_and_keeps_controls_wired(self):
        frontend = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn('class="settings-page" id="settingsPage"', frontend)
        self.assertNotIn('id="settingsOverlay"', frontend)
        self.assertIn("document.getElementById('settingsPage').classList.add('active')", frontend)
        self.assertIn("document.querySelectorAll('#settingsPage .settings-tab')", frontend)
        self.assertIn('onclick="saveSettings()"', frontend)
        self.assertIn('onclick="runJav321CoverRetry()"', frontend)
        self.assertIn('/api/library/scrape/retry-jav321-covers', frontend)

    def test_jav321_manual_rescue_only_selects_failed_posterless_watch_files(self):
        original_tasks = library._tasks
        original_loaded = library._tasks_loaded
        original_file = library._TASKS_FILE
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            watch = root / "watch"
            outside = root / "outside"
            watch.mkdir()
            outside.mkdir()
            eligible = watch / "SKY-062.avi"
            ignored = outside / "ABC-123.avi"
            eligible.write_bytes(b"video")
            ignored.write_bytes(b"video")
            library._tasks = {}
            library._tasks_loaded = True
            library._TASKS_FILE = root / "tasks.json"
            try:
                library._task_update(
                    "SKY-062", file=eligible.name, filepath=str(eligible),
                    status="failed", scrape_status="failed",
                    error="poster 未创建；fanart 未创建")
                library._task_update(
                    "ABC-123", file=ignored.name, filepath=str(ignored),
                    status="failed", scrape_status="failed", error="封面获取失败")
                candidates = library._jav321_cover_retry_candidates({
                    "scrape_watch_dir": str(watch)})
                self.assertEqual([(p.name, code) for _, p, code in candidates],
                                 [("SKY-062.avi", "SKY-062")])
                stage = watch / "SKY-062"
                stage.mkdir()
                (stage / "poster.jpg").write_bytes(b"already exists")
                self.assertEqual(library._jav321_cover_retry_candidates({
                    "scrape_watch_dir": str(watch)}), [])
            finally:
                library._tasks = original_tasks
                library._tasks_loaded = original_loaded
                library._TASKS_FILE = original_file

    def test_jav321_manual_rescue_writes_cover_and_continues_original_pipeline(self):
        original_tasks = library._tasks
        original_loaded = library._tasks_loaded
        original_file = library._TASKS_FILE
        original_state = dict(library._jav321_retry_state)
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            watch = root / "watch"
            watch.mkdir()
            video = watch / "SKY-062.avi"
            video.write_bytes(b"video")
            image_file = BytesIO()
            Image.new("RGB", (750, 500), "blue").save(image_file, format="JPEG")
            cover_bytes = image_file.getvalue()
            item = {"code": "SKY-062", "source": "JAV321",
                    "cover": "https://jav321.example/sky062.jpg"}
            config = {"scrape_watch_dir": str(watch),
                      "scrape_jacket_artwork_enabled": True,
                      "archive_enabled": False}
            library._tasks = {}
            library._tasks_loaded = True
            library._TASKS_FILE = root / "tasks.json"
            library._task_update(
                "SKY-062", file=video.name, filepath=str(video),
                status="failed", scrape_status="failed", error="poster 未创建")
            candidates = library._jav321_cover_retry_candidates(config)
            record = {"file": video.name, "code": "SKY-062", "scrape_ok": True,
                      "scrape_error": "", "moved": False,
                      "note": "归档已关闭，保留原处", "time": "now"}
            try:
                with mock.patch.object(jav321, "search_list",
                                       mock.AsyncMock(return_value=[item])), \
                        mock.patch.object(library, "_fetch_cover",
                                          mock.AsyncMock(return_value=cover_bytes)), \
                        mock.patch.object(library, "_process_completed_file",
                                          mock.AsyncMock(return_value=record)) as process:
                    asyncio.run(library._retry_failed_covers_with_jav321(config, candidates))
                stage = watch / "SKY-062"
                self.assertEqual((stage / "fanart.jpg").read_bytes(), cover_bytes)
                with Image.open(stage / "poster.jpg") as poster:
                    self.assertEqual(poster.size, (398, 500))
                process.assert_awaited_once_with(video, config)
                self.assertEqual(library._jav321_retry_state["recovered"], 1)
                self.assertEqual(next(iter(library._tasks.values()))["status"], "success")
            finally:
                library._tasks = original_tasks
                library._tasks_loaded = original_loaded
                library._TASKS_FILE = original_file
                library._jav321_retry_state.clear()
                library._jav321_retry_state.update(original_state)

    def test_failed_tasks_with_same_code_are_kept_per_source_file(self):
        original_tasks = library._tasks
        original_loaded = library._tasks_loaded
        original_file = library._TASKS_FILE
        with tempfile.TemporaryDirectory() as raw:
            library._tasks = {}
            library._tasks_loaded = True
            library._TASKS_FILE = Path(raw) / "tasks.json"
            try:
                library._task_update(
                    "KIRAY-052", file="KIRAY-052.mp4", filepath="/move/one/KIRAY-052.mp4",
                    status="failed", scrape_status="failed", archive_status="failed",
                    error="NFO 未创建; poster 未创建; fanart 未创建")
                library._task_update(
                    "KIRAY-052", file="KIRAY-052-CD2.mp4", filepath="/move/two/KIRAY-052-CD2.mp4",
                    status="success", scrape_status="success", archive_status="success")
                failed = asyncio.run(library.api_tasks(status="failed", q="kiray-052"))
                all_rows = asyncio.run(library.api_tasks(q="KIRAY"))
            finally:
                library._tasks = original_tasks
                library._tasks_loaded = original_loaded
                library._TASKS_FILE = original_file
        self.assertEqual(failed["total"], 1)
        self.assertEqual(failed["tasks"][0]["file"], "KIRAY-052.mp4")
        self.assertEqual(all_rows["total"], 2)

    def test_task_page_exposes_failure_search_and_count(self):
        frontend = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn('id="taskSearch"', frontend)
        self.assertIn('id="taskCount"', frontend)
        self.assertIn("&q=${encodeURIComponent(query)}", frontend)

    def test_failed_scan_final_state_is_not_marked_completed(self):
        previous_processed = set(library._processed)
        previous_recent = list(library._monitor_state["recent"])
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            video = root / "KIRAY-052.mp4"
            video.write_bytes(b"video")
            failed = {"file": video.name, "code": "KIRAY-052", "scrape_ok": False,
                      "scrape_error": "NFO 未创建; poster 未创建; fanart 未创建",
                      "moved": False, "note": "刮削失败，源文件已保留且未规整",
                      "time": "2026-09-07 10:22:16"}
            updates = []
            library._processed.clear()
            try:
                with mock.patch.object(library, "_download_state_snapshot",
                                       mock.AsyncMock(return_value=(True, []))), \
                        mock.patch.object(library, "_manual_group_stability",
                                          return_value=(True, 2, 300)), \
                        mock.patch.object(library, "_manual_file_stability",
                                          return_value=(True, 2, 300)), \
                        mock.patch.object(library, "_process_completed_file",
                                          mock.AsyncMock(return_value=failed)), \
                        mock.patch.object(library, "_task_update",
                                          side_effect=lambda code, **changes:
                                          updates.append((code, changes))):
                    asyncio.run(library._scan_once({
                        "scrape_watch_dir": str(root), "scrape_output_dir": "",
                        "scrape_min_size_mb": 0, "scrape_keep_size_mb": 1,
                    }))
            finally:
                library._processed.clear()
                library._processed.update(previous_processed)
                library._monitor_state["recent"] = previous_recent
        final = updates[-1][1]
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["current"], "failed")
        self.assertEqual(final["scrape_status"], "failed")
        self.assertEqual(final["archive_status"], "skipped")

    def test_cached_actor_metadata_restores_thumb_url_into_nfo(self):
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw) / "movie"
            cache = Path(raw) / "cache" / "Actor A"
            folder.mkdir()
            cache.mkdir(parents=True)
            (cache / "portrait.jpg").write_bytes(b"x" * 2048)
            (cache / "metadata.json").write_text(
                '{"url":"https://img.test/a.jpg","source":"javbus"}', encoding="utf-8")
            nfo = folder / "ABC-123.nfo"
            nfo.write_text("<movie><actor><name>Actor A</name></actor></movie>", encoding="utf-8")
            tree = actor_scraper.ET.parse(nfo)
            result = asyncio.run(actor_scraper.process_movie(
                folder, [{"name": "Actor A", "avatar": ""}], "ABC-123",
                {"actor_scrape_cache_dir": str(Path(raw) / "cache"),
                 "actor_scrape_sources": ["javbus"],
                 "actor_scrape_lookup_by_code": True,
                 "actor_scrape_write_nfo": True,
                 "scrape_actor_thumb_in_nfo": True},
                nfo, tree, sync_emby=False))
            written = nfo.read_text(encoding="utf-8")
        self.assertEqual(result["saved"], 1)
        self.assertIn("<thumb>https://img.test/a.jpg</thumb>", written)

    def test_local_actor_image_without_metadata_recovers_url_without_download(self):
        original_code_lookup = actor_scraper._actors_by_code
        original_download = actor_scraper._download
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw) / "movie"
            actors_dir = folder / "actors"
            actors_dir.mkdir(parents=True)
            (actors_dir / "Actor A.jpg").write_bytes(b"x" * 2048)
            nfo = folder / "ABC-123.nfo"
            nfo.write_text("<movie><actor><name>Actor A</name></actor></movie>", encoding="utf-8")
            tree = actor_scraper.ET.parse(nfo)

            async def fake_lookup(*_args, **_kwargs):
                return [{"name": "Actor A", "avatar": "https://img.test/recovered.jpg"}]

            async def fail_download(*_args, **_kwargs):
                raise AssertionError("existing portrait must not be downloaded again")

            actor_scraper._actors_by_code = fake_lookup
            actor_scraper._download = fail_download
            try:
                result = asyncio.run(actor_scraper.process_movie(
                    folder, [{"name": "Actor A", "avatar": ""}], "ABC-123",
                    {"actor_scrape_cache_dir": str(Path(raw) / "cache"),
                     "actor_scrape_sources": ["javbus"],
                     "actor_scrape_lookup_by_code": True,
                     "actor_scrape_write_nfo": True,
                     "scrape_actor_thumb_in_nfo": True},
                    nfo, tree, sync_emby=False))
            finally:
                actor_scraper._actors_by_code = original_code_lookup
                actor_scraper._download = original_download
            metadata = (Path(raw) / "cache" / "Actor A" / "metadata.json").read_text(encoding="utf-8")
            written = nfo.read_text(encoding="utf-8")
        self.assertEqual(result["saved"], 1)
        self.assertIn("<thumb>https://img.test/recovered.jpg</thumb>", written)
        self.assertIn("https://img.test/recovered.jpg", metadata)

    def test_permanent_actor_portrait_404_is_removed_from_nfo(self):
        original_download = actor_scraper._download
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw) / "movie"
            folder.mkdir()
            nfo = folder / "FNS-232.nfo"
            nfo.write_text("""<movie><uniqueid>FNS-232</uniqueid><actor>
              <name>Actor A</name><thumb>https://img.test/missing.jpg</thumb>
            </actor></movie>""", encoding="utf-8")
            tree = actor_scraper.ET.parse(nfo)

            async def gone(*_args, **_kwargs):
                return None, "gone"

            actor_scraper._download = gone
            try:
                result = asyncio.run(actor_scraper.process_movie(
                    folder, [{"name": "Actor A",
                              "avatar": "https://img.test/missing.jpg"}], "FNS-232",
                    {"actor_scrape_lookup_by_code": False,
                     "actor_scrape_write_nfo": True,
                     "scrape_actor_thumb_in_nfo": True,
                     "actor_scrape_cache_dir": str(Path(raw) / "cache")},
                    nfo, tree, sync_emby=False))
            finally:
                actor_scraper._download = original_download
            written = nfo.read_text(encoding="utf-8")
        self.assertEqual(result["saved"], 0)
        self.assertNotIn("<thumb>", written)

    def test_emby_archive_root_maps_only_current_movie_folder(self):
        with tempfile.TemporaryDirectory() as raw:
            archive = Path(raw) / "archive"
            folder = archive / "202608" / "SAN-475"
            folder.mkdir(parents=True)
            (folder / "SAN-475.mp4").write_bytes(b"video")
            (folder / "SAN-475.nfo").write_text("<movie/>", encoding="utf-8")
            (folder / "ignore.jpg").write_bytes(b"cover")
            paths, error = actor_scraper._emby_media_paths(folder, {
                "scrape_output_dir": str(archive),
                "emby_media_root": "/data/av/jp",
            })
        self.assertEqual(error, "")
        self.assertEqual(paths, [
            "/data/av/jp/202608/SAN-475",
            "/data/av/jp/202608/SAN-475/SAN-475.mp4",
            "/data/av/jp/202608/SAN-475/SAN-475.nfo",
        ])

    def test_library_syncs_emby_only_after_archive_finishes(self):
        original_scrape = library._scrape_one
        original_archive = library._archive_file
        original_sync = actor_scraper.sync_emby_folder
        events = []
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            video = root / "downloads" / "SAN-475.mp4"
            video.parent.mkdir()
            video.write_bytes(b"video")
            target = root / "archive" / "202608" / "SAN-475"

            async def fake_scrape(*_args, **_kwargs):
                events.append("scrape")
                return {"success": True, "code": "SAN-475", "actors": [
                    {"name": "Actor A", "avatar": "https://img/a.jpg"}],
                    "actor_images_saved": 1, "title_original": "", "folder_title": ""}

            def fake_archive(*_args, **_kwargs):
                events.append("archive")
                target.mkdir(parents=True)
                (target / "SAN-475.mp4").write_bytes(b"video")
                return {"archived": True, "moved_original": False,
                        "target_dir": str(target), "files": ["SAN-475.mp4"]}

            async def fake_sync(folder, _config, code, _actors):
                events.append("emby")
                self.assertEqual(folder, target)
                self.assertEqual(code, "SAN-475")
                self.assertTrue((folder / "SAN-475.mp4").exists())
                return {"emby_updated": 1, "message": "ok"}

            library._scrape_one = fake_scrape
            library._archive_file = fake_archive
            actor_scraper.sync_emby_folder = fake_sync
            try:
                result = asyncio.run(library._process_completed_file(video, {
                    "scrape_output_dir": str(root / "archive"),
                    "scrape_meta_enabled": True, "scrape_organize_enabled": True,
                    "archive_enabled": True, "archive_mode": "hardlink",
                    "archive_by_month": True, "scrape_move_on_fail": True,
                    "scrape_watch_dir": str(video.parent),
                    "emby_actor_sync_enabled": True,
                }))
            finally:
                library._scrape_one = original_scrape
                library._archive_file = original_archive
                actor_scraper.sync_emby_folder = original_sync
        self.assertEqual(events, ["scrape", "archive", "emby"])
        self.assertEqual(result["emby_updated"], 1)

    def test_javbus_current_star_link_portrait_markup(self):
        html = """
        <div class="container"><h3>SDMUA-095 title</h3></div>
        <div class="star-name">
          <a href="https://www.javbus.com/star/s0i">優梨まいな</a>
        </div>
        """
        detail = _javbus_base.parse_detail(
            html, "https://www.javbus.com/SDMUA-095",
            "https://www.javbus.com", "JavBus")
        self.assertEqual(detail["actors"], [{
            "name": "優梨まいな",
            "avatar": "https://www.javbus.com/pics/actress/s0i_a.jpg",
        }])

    def test_javbus_multi_actor_rejects_placeholder_portrait(self):
        html = """
        <div class="container"><h3>SAN-477 title</h3></div>
        <a href="https://www.javbus.com/star/u3u">
          <img src="/pics/actress/u3u_a.jpg" title="優木なお">
        </a>
        <div class="star-name"><a href="https://www.javbus.com/star/u3u">優木なお</a></div>
        <a href="https://www.javbus.com/star/13vj">
          <img src="https://pics.dmm.co.jp/mono/actjpgs/nowprinting.gif" title="尋井うみ">
        </a>
        <div class="star-name"><a href="https://www.javbus.com/star/13vj">尋井うみ</a></div>
        """
        detail = _javbus_base.parse_detail(
            html, "https://www.javbus.com/SAN-477",
            "https://www.javbus.com", "JavBus")
        self.assertEqual([actor["name"] for actor in detail["actors"]],
                         ["優木なお", "尋井うみ"])
        self.assertTrue(detail["actors"][0]["avatar"].endswith("/u3u_a.jpg"))
        self.assertEqual(detail["actors"][1]["avatar"], "")

    def test_read_nfo_deduplicates_multi_actor_entries(self):
        with tempfile.TemporaryDirectory() as raw:
            nfo = Path(raw) / "ABC-123.nfo"
            nfo.write_text("""<movie>
              <actor><name>Actor A</name><thumb>https://img/a.jpg</thumb></actor>
              <actor><name>Actor-A</name><thumb>https://img/duplicate.jpg</thumb></actor>
              <actor><name>Actor B</name><thumb>https://img/nowprinting.gif</thumb></actor>
            </movie>""", encoding="utf-8")
            _tree, actors, _code = actor_scraper._read_nfo(nfo)
        self.assertEqual(actors, [
            {"name": "Actor A", "avatar": "https://img/a.jpg"},
            {"name": "Actor B", "avatar": ""},
        ])

    def test_actor_details_keep_already_loaded_live_result(self):
        original_search = actor_scraper.search
        original_enrich = actor_scraper.enrich

        async def fake_search(**_kwargs):
            return [{"code": "SDMUA-095", "detail_loaded": True,
                     "actors": [{"name": "優梨まいな", "avatar": "https://live/a.jpg"}]}]

        async def stale_enrich(*_args, **_kwargs):
            raise AssertionError("已加载的详情不应再次读取旧缓存")

        actor_scraper.search = fake_search
        actor_scraper.enrich = stale_enrich
        try:
            rows = asyncio.run(actor_scraper._details(
                "SDMUA-095", "code", "javbus", None))
        finally:
            actor_scraper.search = original_search
            actor_scraper.enrich = original_enrich
        self.assertEqual(rows[0]["actors"][0]["avatar"], "https://live/a.jpg")

    def test_download_completion_uses_client_api_fields(self):
        # 即使磁盘已预分配到最终大小，只要下载器进度/剩余字节未完成就必须是 False。
        self.assertFalse(qbittorrent._torrent_completed({
            "progress": 0.35, "amount_left": 1024, "size": 10_000_000_000}))
        self.assertTrue(qbittorrent._torrent_completed({
            "progress": 1.0, "amount_left": 0, "size": 10_000_000_000}))
        self.assertFalse(transmission._torrent_completed({
            "percentDone": 0.8, "leftUntilDone": 2048, "totalSize": 10_000_000_000}))
        self.assertTrue(transmission._torrent_completed({
            "percentDone": 1.0, "leftUntilDone": 0, "totalSize": 10_000_000_000}))

    def test_matches_downloader_task_across_mount_prefixes(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw)
            video = watch / "SAN-475" / "part1.mp4"
            video.parent.mkdir()
            video.write_bytes(b"x")
            task = {"name": "SAN-475", "content_path": "/downloads/SAN-475",
                    "completed": False}
            self.assertIs(library._match_downloader_torrent(video, watch, [task]), task)
            tr_task = {"name": "different", "files": ["SAN-475/part1.mp4"],
                       "completed": False}
            self.assertIs(library._match_downloader_torrent(video, watch, [tr_task]), tr_task)

    def test_downloader_state_prefers_api_without_temp_suffix(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw)
            video = watch / "ABC-123.mp4"
            video.write_bytes(b"movie")
            pending = {"name": "ABC-123", "completed": False}
            done = {"name": "ABC-123", "completed": True}
            state, task = library._file_download_state(video, watch, [pending])
            self.assertEqual(state, "downloading")
            self.assertIs(task, pending)
            state, task = library._file_download_state(video, watch, [done])
            self.assertEqual(state, "completed")
            self.assertIs(task, done)

    def test_downloader_state_matches_single_file_by_stem(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw)
            video = watch / "ABC-123.mp4"
            video.write_bytes(b"movie")
            task = {"name": "ABC-123.mkv", "completed": False}
            self.assertEqual(
                library._file_download_state(video, watch, [task])[0],
                "downloading")

    def test_downloader_query_failure_is_not_empty_task_list(self):
        async def failed_list(_config):
            return None

        original = library._download_state_snapshot
        async def snapshot(_config):
            tasks = await failed_list(_config)
            return (False, []) if tasks is None else (True, tasks)
        library._download_state_snapshot = snapshot
        try:
            self.assertEqual(asyncio.run(library._download_state_snapshot({})),
                             (False, []))
        finally:
            library._download_state_snapshot = original

    def test_keeps_unique_and_large_videos_and_drops_small_ad(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            main = root / "ABC-123.mp4"
            large = root / "bonus.mp4"
            ad = root / "ad.mp4"
            main.write_bytes(b"x" * 1000)
            large.write_bytes(b"x" * 600)
            ad.write_bytes(b"x" * 10)
            keep, drop = library.classify_videos(
                [main, large, ad], str(root), min_bytes=100, keep_bytes=500)
            self.assertIn(main, keep)
            self.assertIn(large, keep)
            self.assertIn(ad, drop)

    def test_segment_marker_is_never_dropped(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            main = root / "ABC-123-CD1.mp4"
            second = root / "ABC-123-CD2.mp4"
            main.write_bytes(b"x" * 1000)
            second.write_bytes(b"x" * 150)
            keep, drop = library.classify_videos(
                [main, second], str(root), min_bytes=200, keep_bytes=500)
            self.assertIn(second, keep)
            self.assertNotIn(second, drop)

    def test_same_duration_different_resolution_is_quality_variant(self):
        a = Path("ABC-123 source-a.mp4")
        b = Path("ABC-123 source-b.mp4")
        original = library._probe_video
        facts = {
            a: {"duration": 7200.0, "width": 1920, "height": 1080, "codec": "h264"},
            b: {"duration": 7201.0, "width": 3840, "height": 2160, "codec": "hevc"},
        }
        library._probe_video = lambda path: facts[path]
        try:
            self.assertTrue(library._is_quality_variant(a, b))
        finally:
            library._probe_video = original

    def test_real_cd_parts_are_not_quality_variants(self):
        a = Path("ABC-123-CD1.mp4")
        b = Path("ABC-123-CD2.mp4")
        original = library._probe_video
        facts = {
            a: {"duration": 3600.0, "width": 1920, "height": 1080, "codec": "h264"},
            b: {"duration": 4100.0, "width": 1920, "height": 1080, "codec": "h264"},
        }
        library._probe_video = lambda path: facts[path]
        try:
            self.assertFalse(library._is_quality_variant(a, b))
        finally:
            library._probe_video = original

    def test_only_higher_resolution_variant_is_archive_representative(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            low = root / "ABC-123 source-a.mp4"
            high = root / "ABC-123 source-b.mp4"
            low.write_bytes(b"low")
            high.write_bytes(b"high quality")
            original = library._probe_video
            facts = {
                low: {"duration": 7200.0, "width": 1280, "height": 720, "codec": "h264"},
                high: {"duration": 7201.0, "width": 3840, "height": 2160, "codec": "hevc"},
            }
            library._probe_video = lambda path: facts[path]
            try:
                self.assertTrue(library._is_nonpreferred_variant(low, "ABC-123", str(root)))
                self.assertFalse(library._is_nonpreferred_variant(high, "ABC-123", str(root)))
                self.assertEqual(library._part_suffix(high, "ABC-123", str(root)), "")
            finally:
                library._probe_video = original

    def test_artwork_uses_independent_sample_for_fanart(self):
        self.assertEqual(
            library._artwork_urls({
                "cover": "https://img/poster.jpg",
                "samples": ["https://img/poster.jpg", "https://img/backdrop.jpg"],
            }),
            ("https://img/poster.jpg", "https://img/backdrop.jpg"),
        )
        self.assertEqual(
            library._artwork_urls({"cover": "https://img/poster.jpg", "samples": []}),
            ("https://img/poster.jpg", "https://img/poster.jpg"),
        )

    def test_artwork_merge_fills_missing_fields_without_overwrite(self):
        def png(width, height):
            return (b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
                    + width.to_bytes(4, "big") + height.to_bytes(4, "big"))

        self.assertFalse(library._is_fanart_image(png(800, 1200)))
        self.assertFalse(library._is_fanart_image(png(600, 338)))
        self.assertTrue(library._is_fanart_image(png(1280, 720)))

        source = Image.new("RGB", (1500, 1000), "red")
        source.paste(Image.new("RGB", (750, 1000), "blue"), (750, 0))
        raw = BytesIO()
        source.save(raw, format="JPEG", quality=95)
        unchanged, rejected = library._poster_bytes(raw.getvalue())
        self.assertFalse(rejected)
        self.assertEqual(unchanged, raw.getvalue())
        poster, cropped = library._poster_bytes(raw.getvalue(), confirmed_jacket=True)
        with Image.open(BytesIO(poster)) as image:
            self.assertTrue(cropped)
            self.assertEqual(image.size, (795, 1000))
            # The crop includes a narrow strip left of the centre seam while
            # retaining the complete right/front panel.
            self.assertGreater(image.getpixel((20, 500))[0], 150)
            self.assertGreater(image.getpixel((700, 500))[2], 200)

        self.assertTrue(library._is_confirmed_jacket_cover({
            "source": "JavBus",
            "cover": "https://img.example/pics/cover/abc_b.jpg",
            "samples": ["https://img.example/samples/abc-1.jpg"],
        }, "https://img.example/pics/cover/abc_b.jpg"))
        self.assertTrue(library._is_confirmed_jacket_cover({
            "source": "JavDB",
            "cover": "https://c0.jdbstatic.com/covers/ab/cover.jpg",
            "samples": [],
        }, "https://c0.jdbstatic.com/covers/ab/cover.jpg"))
        self.assertFalse(library._is_confirmed_jacket_cover({
            "source": "JavDB",
            "cover": "https://c0.jdbstatic.com/samples/still.jpg",
            "samples": ["https://c0.jdbstatic.com/samples/still.jpg"],
        }, "https://c0.jdbstatic.com/samples/still.jpg"))

        movie = {"cover": "https://primary/poster.jpg", "samples": []}
        self.assertTrue(library._merge_artwork(movie, {
            "cover": "https://fallback/poster.jpg",
            "samples": ["https://fallback/fanart.jpg"],
        }, "javdb"))
        self.assertEqual(movie["cover"], "https://primary/poster.jpg")
        self.assertEqual(movie["samples"], ["https://fallback/fanart.jpg"])
        self.assertEqual(movie["fanart_source"], "javdb")

    def test_artwork_backfill_stops_after_first_successful_source(self):
        import scrapers
        movie = {
            "code": "ABC-123", "cover": "https://primary/poster.jpg", "samples": [],
            "source": "JavBus", "url": "https://javbus/item",
            "source_urls": {
                "JavBus": "https://javbus/item",
                "JavDB": "https://javdb/item",
                "AVSOX": "https://avsox/item",
            },
        }
        original = scrapers.enrich
        calls = []

        async def fake_enrich(items, **kwargs):
            calls.append(items[0]["source"])
            return [{"samples": ["https://javdb/fanart.jpg"]}]

        scrapers.enrich = fake_enrich
        try:
            asyncio.run(library._backfill_artwork(
                movie, "ABC-123",
                {"sources": ["javbus", "javdb", "avsox"],
                 "scrape_artwork_fallback_limit": 2}, None))
        finally:
            scrapers.enrich = original
        self.assertEqual(calls, ["javdb"])
        self.assertEqual(movie["samples"], ["https://javdb/fanart.jpg"])

    def test_artwork_backfill_continues_to_next_enabled_source(self):
        import scrapers
        movie = {
            "code": "ABC-123", "cover": "https://primary/poster.jpg", "samples": [],
            "source_urls": {
                "JavDB": "https://javdb/item",
                "AVSOX": "https://avsox/item",
                "JavBus": "https://javbus/item",
            },
        }
        original = scrapers.enrich
        calls = []

        async def fake_enrich(items, **kwargs):
            source = items[0]["source"]
            calls.append(source)
            if source == "avsox":
                return [{"samples": ["https://avsox/fanart.jpg"]}]
            return [None]

        scrapers.enrich = fake_enrich
        try:
            asyncio.run(library._backfill_artwork(
                movie, "ABC-123",
                {"sources": ["javbus", "javdb", "avsox"],
                 "scrape_artwork_fallback_limit": 1}, None))
        finally:
            scrapers.enrich = original
        self.assertEqual(calls, ["javdb", "avsox"])
        self.assertEqual(movie["samples"], ["https://avsox/fanart.jpg"])

    def test_artwork_timeouts_do_not_consume_effective_source_limit(self):
        import scrapers
        movie = {
            "code": "ABC-123", "cover": "https://primary/poster.jpg", "samples": [],
            "source_urls": {
                "DMM/FANZA": "dmmapi://abc00123",
                "JavDB": "https://javdb/item",
            },
        }
        original = scrapers.enrich
        calls = []

        async def fake_enrich(items, **kwargs):
            source = items[0]["source"]
            calls.append(source)
            if source == "javdb":
                return [({"samples": ["https://javdb/fanart.jpg"]}, "ok")]
            return [(None, "timeout")]  # 模拟 DMM 超时/请求失败

        scrapers.enrich = fake_enrich
        try:
            asyncio.run(library._backfill_artwork(
                movie, "ABC-123",
                {"sources": ["dmm", "jav321", "javdb"],
                 "scrape_artwork_fallback_limit": 1}, None))
        finally:
            scrapers.enrich = original
        self.assertEqual(calls, ["dmm", "javdb"])
        self.assertEqual(movie["samples"], ["https://javdb/fanart.jpg"])

    def test_ambiguous_same_code_files_are_not_guessed_as_cd_parts(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            first = root / "ABC-123 main.mp4"
            second = root / "ABC-123 alternate.mp4"
            first.write_bytes(b"first")
            second.write_bytes(b"second")
            with mock.patch.object(library, "_probe_video", return_value={}):
                self.assertEqual(library._part_suffix(first, "ABC-123", str(root)), "")
                self.assertEqual(library._part_suffix(second, "ABC-123", str(root)), "")

    def test_explicit_filename_code_wins_over_repeated_outer_folder_code(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw)
            video = watch / "XYZ-999" / "XYZ-999" / "ABC-123.mp4"
            video.parent.mkdir(parents=True)
            video.write_bytes(b"movie")
            self.assertEqual(library._recognize_code(video, str(watch)), "ABC-123")

    def test_bare_part01_inherits_folder_code(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw)
            folder = watch / "ABC-123"
            folder.mkdir()
            first = folder / "PART01.mp4"
            second = folder / "PART02.mp4"
            first.write_bytes(b"one")
            second.write_bytes(b"two")
            self.assertEqual(library._recognize_code(first, str(watch)), "ABC-123")
            self.assertEqual(library._part_suffix(first, "ABC-123", str(watch)), "-cd1")
            self.assertEqual(library._part_suffix(second, "ABC-123", str(watch)), "-cd2")

    def test_explicit_extra_marker_detection_is_conservative(self):
        self.assertFalse(library._has_explicit_extra_marker(Path("video2.mp4")))
        self.assertTrue(library._has_explicit_extra_marker(Path("site-promo.mp4")))
        self.assertTrue(library._has_explicit_extra_marker(Path("广告.mp4")))

    def test_configured_small_file_rule_keeps_segment_protection(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw)
            folder = watch / "ABC-123"
            folder.mkdir()
            main = folder / "ABC-123.mp4"
            small = folder / "video2.mp4"
            large_unknown = folder / "video-extra.mp4"
            segment = folder / "PART02.mp4"
            main.write_bytes(b"m" * 1000)
            small.write_bytes(b"s" * 50)
            large_unknown.write_bytes(b"u" * 200)
            segment.write_bytes(b"p" * 50)
            _keep, drop = library.classify_videos(
                [main, small, large_unknown, segment], str(watch),
                min_bytes=100, keep_bytes=500)
            self.assertTrue(library._should_delete_extra(
                small, str(watch), 50, 100, drop))
            self.assertFalse(library._should_delete_extra(
                large_unknown, str(watch), 200, 100, drop))
            self.assertFalse(library._should_delete_extra(
                segment, str(watch), 50, 100, {segment}))

    def test_single_code_c_is_not_treated_as_cd3(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            video = root / "NACR-629-C.mp4"
            video.write_bytes(b"movie")
            self.assertEqual(library._part_suffix(video, "NACR-629", str(root)), "")
            self.assertFalse(library._multipart_parts(video, "NACR-629", str(root)))

            result = library._archive_file(
                video, str(root / "archive"), "NACR-629", mode="copy",
                rename=True, watch_dir=str(root), folder_name="NACR-629",
                by_month=False, min_bytes=100, keep_bytes=500)
            self.assertTrue(result["archived"])
            self.assertTrue((root / "archive" / "NACR-629" / "NACR-629-C.mp4").exists())

    def test_multipart_requires_complete_same_code_sequence_after_ad_filtering(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            videos = [root / f"ABC-123-{suffix}.mp4" for suffix in ("A", "B", "C")]
            for video in videos:
                video.write_bytes(b"x" * 1000)
            self.assertEqual(library._part_suffix(videos[2], "ABC-123", str(root),
                                                   min_bytes=100, keep_bytes=500), "-cd3")

            videos[1].unlink()
            self.assertEqual(library._part_suffix(videos[2], "ABC-123", str(root),
                                                   min_bytes=100, keep_bytes=500), "")

    def test_multipart_groups_explicit_codes_inside_collection(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            first = root / "ABC-123-A.mp4"
            second = root / "ABC-123-B.mp4"
            other = root / "XYZ-999.mp4"
            for video in (first, second, other):
                video.write_bytes(b"x" * 1000)
            self.assertEqual(library._part_suffix(first, "ABC-123", str(root),
                                                   min_bytes=100, keep_bytes=500), "-cd1")
            self.assertEqual(library._part_suffix(second, "ABC-123", str(root),
                                                   min_bytes=100, keep_bytes=500), "-cd2")
            self.assertEqual(library._part_suffix(other, "XYZ-999", str(root),
                                                   min_bytes=100, keep_bytes=500), "")

    def test_incomplete_qbittorrent_segment_is_not_multipart_evidence(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            first = root / "ABC-123-A.mp4"
            second = root / "ABC-123-B.mp4"
            first.write_bytes(b"part one")
            second.write_bytes(b"part two")
            (root / "ABC-123-B.mp4.!qB").write_bytes(b"")
            self.assertEqual(library._part_suffix(first, "ABC-123", str(root),
                                                   min_bytes=100, keep_bytes=500), "")

    def test_untracked_preallocated_file_requires_observation_window(self):
        with tempfile.TemporaryDirectory() as raw:
            video = Path(raw) / "ABC-123.mp4"
            video.write_bytes(b"x" * 1000)
            st = video.stat()
            library._size_history.pop(str(video), None)
            settled, count, observed = library._manual_file_stability(
                video, st, stable_needed=2, settle_seconds=60, now=1000)
            self.assertFalse(settled)
            self.assertEqual(count, 1)
            self.assertEqual(observed, 0)

            settled, count, observed = library._manual_file_stability(
                video, st, stable_needed=2, settle_seconds=60, now=1060)
            self.assertTrue(settled)
            self.assertEqual(count, 2)
            self.assertEqual(observed, 60)

            video.write_bytes(b"y" * 1001)
            changed = video.stat()
            settled, count, _ = library._manual_file_stability(
                video, changed, stable_needed=2, settle_seconds=60, now=1120)
            self.assertFalse(settled)
            self.assertEqual(count, 1)

    def test_untracked_multipart_folder_restarts_quiet_window_for_new_segment(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            first = root / "ABC-123-CD1.mp4"
            first.write_bytes(b"part one")
            key = "test:multipart"
            library._folder_history.pop(key, None)
            ready, count, _ = library._manual_group_stability(
                key, [(first, first.stat())], 2, 60, now=1000)
            self.assertFalse(ready)
            self.assertEqual(count, 1)

            ready, count, observed = library._manual_group_stability(
                key, [(first, first.stat())], 2, 60, now=1300)
            self.assertTrue(ready)
            self.assertEqual(observed, 300)

            second = root / "ABC-123-CD2.mp4"
            second.write_bytes(b"part two")
            ready, count, observed = library._manual_group_stability(
                key, [(first, first.stat()), (second, second.stat())],
                2, 60, now=1301)
            self.assertFalse(ready)
            self.assertEqual(count, 1)
            self.assertEqual(observed, 0)

    def test_nested_segments_share_top_level_download_batch(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw) / "watch"
            first = watch / "ABC-123" / "disc1" / "A.mp4"
            second = watch / "ABC-123" / "disc2" / "B.mp4"
            first.parent.mkdir(parents=True)
            second.parent.mkdir(parents=True)
            first.write_bytes(b"one")
            second.write_bytes(b"two")
            self.assertEqual(
                library._manual_group_key(first, watch),
                library._manual_group_key(second, watch))

    def test_root_segments_with_same_code_share_download_batch(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw)
            first = watch / "ABC-123-CD1.mp4"
            second = watch / "ABC-123-CD2.mp4"
            self.assertEqual(
                library._manual_group_key(first, watch),
                library._manual_group_key(second, watch))
            other_watch = watch / "other-watch"
            self.assertNotEqual(
                library._manual_group_key(first, watch),
                library._manual_group_key(other_watch / first.name, other_watch))

    def test_unfinished_artifact_blocks_batch_before_final_video_appears(self):
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw) / "ABC-123"
            folder.mkdir()
            (folder / "ABC-123-CD2.mp4.xltd").write_bytes(b"downloading")
            self.assertTrue(library._has_download_artifact(folder))

    def test_scan_isolates_root_download_markers_by_movie(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw)
            movie = watch / "JUR-032.UC-LTX.4k.x265.mp4"
            other_movie = watch / "XYZ-456.mp4"
            for video in (movie, other_movie):
                video.write_bytes(b"movie")
            same_code = watch / "JUR-032-CD2.mp4.!qB"
            same_code.write_bytes(b"downloading")
            (watch / "ABC-123.mp4.xltd").write_bytes(b"unrelated root download")
            subfolder = watch / "JUR-032"
            subfolder.mkdir()
            (subfolder / "JUR-032.mp4.part").write_bytes(b"separate download")
            config = {"scrape_watch_dir": str(watch), "scrape_min_size_mb": 0}
            process = mock.AsyncMock(return_value={"scrape_ok": True, "moved": False})
            with mock.patch.object(library, "_download_state_snapshot",
                                   new=mock.AsyncMock(return_value=(True, []))), \
                    mock.patch.object(library, "_process_completed_file", process), \
                    mock.patch.object(library, "_load_processed"), \
                    mock.patch.object(library, "_load_tasks"), \
                    mock.patch.object(library, "_load_retries"), \
                    mock.patch.object(library, "_save_processed"), \
                    mock.patch.object(library, "_save_retries"), \
                    mock.patch.object(library, "_task_update"), \
                    mock.patch.object(library, "_record_recent"), \
                    mock.patch.multiple(library, _size_history={}, _folder_history={},
                                        _processed=set(), _processed_sig={}, _retry_states={}), \
                    mock.patch.object(library.time, "time", return_value=1000) as now:
                self.assertEqual(asyncio.run(library._scan_once(config)), 0)
                now.return_value = 1300
                self.assertEqual(asyncio.run(library._scan_once(config)), 1)
                process.assert_awaited_once_with(other_movie, config, multipart_parts=None)

                same_code.unlink()
                now.return_value = 1301
                self.assertEqual(asyncio.run(library._scan_once(config)), 0)
                now.return_value = 1601
                self.assertEqual(asyncio.run(library._scan_once(config)), 1)
                process.assert_awaited_with(movie, config, multipart_parts=None)

    def test_scan_never_deletes_extra_before_manual_folder_is_stable(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw) / "watch"
            folder = watch / "ABC-123"
            folder.mkdir(parents=True)
            movie = folder / "ABC-123.mp4"
            extra = folder / "video2.mp4"
            movie.write_bytes(b"main")
            extra.write_bytes(b"promo")
            process = mock.AsyncMock(return_value={"scrape_ok": True, "moved": False})
            config = {
                "scrape_watch_dir": str(watch),
                "scrape_output_dir": "",
                "scrape_stable_checks": 2,
                "scrape_settle_seconds": 300,
                "scrape_min_size_mb": 0,
                "scrape_keep_size_mb": 1,
                "scrape_organize_enabled": True,
                "scrape_delete_extras": True,
            }
            with mock.patch.object(library, "_download_state_snapshot",
                                   new=mock.AsyncMock(return_value=(True, []))), \
                    mock.patch.object(library, "_process_completed_file", process), \
                    mock.patch.object(library.time, "time", return_value=1000):
                count = asyncio.run(library._scan_once(config))
            self.assertEqual(count, 0)
            self.assertTrue(movie.exists())
            self.assertTrue(extra.exists())
            process.assert_not_awaited()

            # Even after the directory becomes eligible, an unmarked smaller
            # video is retained/processed rather than destructively guessed as
            # an advertisement or missing segment.
            with mock.patch.object(library, "_download_state_snapshot",
                                   new=mock.AsyncMock(return_value=(True, []))), \
                    mock.patch.object(library, "_process_completed_file", process), \
                    mock.patch.object(library.time, "time", return_value=1300):
                count = asyncio.run(library._scan_once(config))
            self.assertEqual(count, 2)
            self.assertTrue(movie.exists())
            self.assertTrue(extra.exists())

    def test_unique_code_c_is_hard_subtitle_and_nfo_can_mark_it(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            video = root / "NACR-629-c.mp4"
            video.write_bytes(b"movie")
            self.assertTrue(library._is_hard_subtitle_video(video, "NACR-629"))
            nfo = library._build_nfo({"code": "NACR-629"}, "NACR-629", "",
                                     hard_subtitle=True)
            self.assertIn("<tag>硬字幕</tag>", nfo)

            second = root / "NACR-629-A.mp4"
            second.write_bytes(b"part")
            self.assertFalse(library._is_hard_subtitle_video(video, "NACR-629"))

    def test_letter_digit_code_c_keeps_hard_subtitle_semantics(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            video = root / "T28-304-C.mp4"
            video.write_bytes(b"movie")
            code = library._recognize_code(video)
            self.assertEqual(code, "T28-304")
            self.assertTrue(library._is_hard_subtitle_video(video, code))
            self.assertEqual(library._archive_folder_code(video, code), "T28-304-C")
            self.assertEqual(library._part_suffix(video, code, str(root)), "")

    def test_hard_subtitle_variant_is_kept_in_code_based_archive_folder_name(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            video = root / "NACR-629-C.mp4"
            video.write_bytes(b"movie")
            self.assertEqual(
                library._archive_folder_code(video, "NACR-629"), "NACR-629-C")
            self.assertEqual(
                library._archive_folder_name(
                    library._archive_folder_code(video, "NACR-629"),
                    "Title", "", [], {"scrape_folder_naming": "code_title"}),
                "NACR-629-C Title")

    def test_hard_subtitle_poster_badge_is_visible_and_uses_safe_fallback(self):
        source = Image.new("RGB", (320, 480), "black")
        raw = BytesIO()
        source.save(raw, format="JPEG")
        badge = library._hard_subtitle_poster_bytes(raw.getvalue())
        with Image.open(BytesIO(badge)) as image:
            self.assertEqual(image.size, (320, 480))
            # The lower-right badge must contain more than the unchanged
            # black poster background.
            self.assertTrue(any(pixel != (0, 0, 0) for pixel in image.crop((220, 390, 320, 480)).getdata()))

    def test_subtitle_badges_are_bundled_images_and_scale_without_runtime_fonts(self):
        assets = Path(library.__file__).resolve().parent / "assets"
        self.assertTrue((assets / "hard-subtitle-badge.png").is_file())
        self.assertTrue((assets / "subtitle-badge.png").is_file())
        source = Image.new("RGB", (480, 800), "black")
        raw = BytesIO()
        source.save(raw, format="JPEG")
        for hard in (True, False):
            output = library._subtitle_poster_bytes(raw.getvalue(), hard)
            with Image.open(BytesIO(output)) as image:
                self.assertEqual(image.size, (480, 800))

    def test_external_subtitle_requires_exact_video_stem(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            video = root / "ABC-123.mkv"
            video.write_bytes(b"movie")
            self.assertFalse(library._has_external_subtitle(video))

            (root / "ABC-123.zh.srt").write_text("1", encoding="utf-8")
            self.assertTrue(library._has_external_subtitle(video))
            (root / "ABC-123.zh.srt").unlink()
            (root / "ABC-123.comment.srt").write_text("1", encoding="utf-8")
            self.assertFalse(library._has_external_subtitle(video))
            (root / "ABC-123.srt").write_text("1", encoding="utf-8")
            self.assertTrue(library._has_external_subtitle(video))

    def test_hard_subtitle_badge_has_priority_over_external_subtitle_badge(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            video = root / "ABC-123-C.mp4"
            video.write_bytes(b"movie")
            (root / "ABC-123-C.srt").write_text("1", encoding="utf-8")
            self.assertTrue(library._is_hard_subtitle_video(video, "ABC-123"))
            self.assertTrue(library._has_external_subtitle(video))
            # The scrape branch uses hard_subtitle first, so the two badges
            # cannot overlap when both signals are present.
            self.assertNotEqual(
                library._subtitle_badge_bytes((160, 56), True),
                library._subtitle_badge_bytes((160, 56), False))

    def test_hard_subtitle_uniqueness_is_scoped_to_each_code(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            first = root / "NACR-629-C.mp4"
            other = root / "SSIS-461-c.mp4"
            first.write_bytes(b"first")
            other.write_bytes(b"other")

            self.assertTrue(library._is_hard_subtitle_video(first, "NACR-629"))
            self.assertTrue(library._is_hard_subtitle_video(other, "SSIS-461"))

            same_code_part = root / "NACR-629-A.mp4"
            same_code_part.write_bytes(b"part")
            self.assertFalse(library._is_hard_subtitle_video(first, "NACR-629"))
            self.assertTrue(library._is_hard_subtitle_video(other, "SSIS-461"))

    def test_jav321_parser_keeps_cover_and_sample_separate(self):
        html = """
        <html><h3>ABC-123 Sample title</h3><div>品番：ABC-123</div>
        <div class="col-md-3"><img src="/images/cover.jpg"></div>
        <div id="sample-waterfall"><a href="/images/sample1.jpg">sample</a></div>
        </html>
        """
        item = jav321._parse(html, query="ABC-123", url="https://www.jav321.com/video/abc-123")
        self.assertEqual(item["cover"], "https://www.jav321.com/images/cover.jpg")
        self.assertEqual(item["samples"], ["https://www.jav321.com/images/sample1.jpg"])

    def test_jav321_wide_column_dmm_poster_is_not_a_sample(self):
        html = """
        <html><h3>SUN-067 title</h3><div>品番：SUN-067</div>
        <div class="col-md-3"><img src="http://pics.dmm.co.jp/video/sun067ps.jpg"></div>
        <div class="col-md-9">
          <a href="http://pics.dmm.co.jp/video/sun067pl.jpg"><img src="poster.jpg"></a>
          <a href="http://pics.dmm.co.jp/video/sun067jp-1.jpg"><img src="thumb.jpg"></a>
        </div></html>
        """
        item = jav321._parse(html, query="SUN-067", url="https://www.jav321.com/search")
        self.assertEqual(item["samples"], ["http://pics.dmm.co.jp/video/sun067jp-1.jpg"])

    def test_jav321_rejects_nearby_fuzzy_code(self):
        html = """
        <html><h3>ABC-123X Nearby result</h3><div>品番：ABC-123X</div>
        <div class="col-md-3"><img src="/images/wrong.jpg"></div></html>
        """
        self.assertIsNone(jav321._parse(
            html, query="abc-123", url="https://www.jav321.com/search"))

    def test_letter_digit_dash_number_code_is_detected_exactly(self):
        import scrapers
        self.assertEqual(library._extract_code("T28-304.mp4"), "T28-304")
        self.assertEqual(library._extract_code("t28-304.CD1.mp4"), "T28-304")
        self.assertEqual(scrapers.detect_search_mode("T28-304."), "code")

    def test_code_search_filters_nearby_results(self):
        import scrapers

        async def fake_search(*_args, **_kwargs):
            return [
                {"code": "ABC-123X", "source": "JavBus"},
                {"code": "abc_123", "source": "JavBus"},
            ]

        with mock.patch.object(scrapers.javbus, "search_list", fake_search):
            rows, status = asyncio.run(scrapers.search_source_status(
                "ABC-123", "code", "javbus", max_results=3))
        self.assertEqual(status, "ok")
        self.assertEqual([row["code"] for row in rows], ["abc_123"])

    def test_jav321_parser_reads_current_wide_column_gallery(self):
        html = """
        <html><h3>CLOT-041 title</h3><div>品番：CLOT-041</div>
        <div class="col-md-3"><img class="img-responsive" src="/cover/clot041.jpg"></div>
        <div class="col-md-9" id="video_info">
          <a href="https://pics.test/clot041jp-1.jpg"><img src="/thumb/one.jpg"></a>
          <picture><source srcset="https://pics.test/clot041jp-2.webp 1x"></picture>
          <img data-lazy-src="https://pics.test/clot041jp-3.jpg">
          <img src="/images/logo.png">
        </div></html>
        """
        item = jav321._parse(
            html, query="CLOT-041", url="https://www.jav321.com/video/clot00041")
        self.assertEqual(item["cover"], "https://www.jav321.com/cover/clot041.jpg")
        self.assertEqual(item["samples"], [
            "https://pics.test/clot041jp-1.jpg",
            "https://pics.test/clot041jp-2.webp",
            "https://pics.test/clot041jp-3.jpg",
        ])

    def test_dmm_api_mapping_exposes_official_cover_and_samples(self):
        item = dmm._item({
            "content_id": "ssis00123", "title": "Title",
            "imageURL": {"large": "https://pics.dmm.co.jp/cover.jpg"},
            "sampleImageURL": {"sample_l": {"image": ["https://pics.dmm.co.jp/sample.jpg"]}},
            "maker": {"name": "Maker"}, "actress": [{"name": "Actor"}],
        })
        self.assertEqual(item["code"], "SSIS-123")
        self.assertEqual(item["cover"], "https://pics.dmm.co.jp/cover.jpg")
        self.assertEqual(item["samples"], ["https://pics.dmm.co.jp/sample.jpg"])
        self.assertTrue(item["detail_loaded"])

    def test_dmm_code_search_rejects_nonmatching_first_result(self):
        with mock.patch.object(dmm, "_credentials", return_value=("id", "affiliate")), \
             mock.patch.object(dmm, "_api", return_value=[
                 {"content_id": "other00999", "title": "OTHER-999"},
             ]):
            result = asyncio.run(dmm.search_list("ABC-123", "code"))
        self.assertEqual(result, [])

    def test_dmm_graphql_code_search_checks_content_id_and_maps_samples(self):
        rows = [
            {"id": "other00814", "title": "JRZD-814"},
            {"id": "h_086jrzd00814", "sampleImages": [{"largeUrl": "https://pics.test/sample.jpg"}]},
        ]
        with mock.patch.object(dmm, "_credentials", return_value=("", "")), \
             mock.patch.object(dmm, "_graphql", return_value=rows) as graphql:
            results = asyncio.run(scrapers.search("JRZD-814", "code", sources=["dmm"]))
        self.assertIn('queryWord: "jrzd00814"', graphql.call_args.args[2])
        self.assertEqual([item["code"] for item in results], ["JRZD-814"])
        self.assertEqual(results[0]["samples"], ["https://pics.test/sample.jpg"])

    def test_dmm_home_latest_only_requests_enabled_source_and_skips_future(self):
        now = datetime(2026, 11, 7, 12, tzinfo=dmm._JST)
        rows_by_day = [
            [{"id": "abc00100", "deliveryStartAt": "2026-11-07T20:00:00+09:00"},
             {"id": "abc00099", "deliveryStartAt": "2026-11-06T23:00:00+08:00"}],
            [{"id": "abc00098", "deliveryStartAt": "2026-11-06T09:00:00+09:00"}],
        ]
        config = {"show_latest": True, "latest_sources": ["javbus"], "latest_limits": {"dmm": 2}}
        with mock.patch.object(main, "load_config", return_value=config), \
             mock.patch.object(dmm, "datetime", wraps=datetime) as clock, \
             mock.patch.object(dmm, "_graphql", side_effect=rows_by_day) as graphql:
            clock.now.return_value = now
            disabled = asyncio.run(main.api_latest("dmm"))
            self.assertFalse(disabled["success"])
            graphql.assert_not_called()
            config["latest_sources"].append("dmm")
            latest = asyncio.run(main.api_latest("dmm"))
        self.assertEqual([item["code"] for item in latest["results"]], ["ABC-099", "ABC-098"])
        self.assertEqual(latest["results"][0]["release_date"], "2026-11-07")
        self.assertIn('deliveryStartDate: "2026-11-07"', graphql.call_args_list[0].args[2])


class NamingAndTrackerTests(unittest.TestCase):
    def test_javdb_actor_directory_parser_handles_lazy_and_background_images(self):
        html = '''
        <a class="actor-box" href="/actors/abc" title="演员甲">
          <img data-src="//c0.jdbstatic.com/actors/a.jpg" alt="演员甲">
        </a>
        <a href="/actors/def" aria-label="演员乙">
          <span style="background-image:url('/actors/b.webp')"></span>
        </a>'''
        actors = actor_scraper._parse_javdb_actor_directory(html)
        by_name = {item["name"]: item["avatar"] for item in actors}
        self.assertEqual(by_name["演员甲"], "https://c0.jdbstatic.com/actors/a.jpg")
        self.assertEqual(by_name["演员乙"], "https://javdb.com/actors/b.webp")

    def test_only_missing_movie_portrait_enters_javdb_pending_queue(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            movie = root / "movie"
            (movie / "actors").mkdir(parents=True)
            (movie / "actors" / "已有演员.jpg").write_bytes(b"x" * 2048)
            config = {"actor_scrape_cache_dir": str(root / "cache"),
                      "actor_javdb_directory_enabled": True}
            asyncio.run(actor_scraper._queue_javdb_pending(
                [{"name": "已有演员"}, {"name": "缺失演员"}], movie, config))
            pending = actor_scraper._load_pending(config)
        self.assertEqual([item["name"] for item in pending.values()], ["缺失演员"])

    def test_javu_search_uses_current_object_parameter_shape(self):
        original = _javu_base._call
        captured = {}

        async def fake_call(bases, method, body, proxy, source):
            captured.update(method=method, body=body)
            return [], bases[0]

        _javu_base._call = fake_call
        try:
            asyncio.run(_javu_base.search_list(
                "https://example.test", "AVSOX", "LOCK-014", "code", None, 6))
        finally:
            _javu_base._call = original
        self.assertEqual(captured["method"], "search")
        self.assertEqual(captured["body"], [{
            "search": "LOCK-014", "page": 1, "pageSize": 30, "lang": "cn"}])

    def test_push_buttons_use_clicked_node_and_page_unique_ids(self):
        frontend = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn('id="qb-${idx}-${i}"', frontend)
        self.assertIn("pushToQb('${escAttr(qbUrl)}', this,", frontend)
        self.assertNotIn('id="qb-${i}"', frontend)

    def test_settings_hide_ineffective_fc2_page_count_but_keep_compat_default(self):
        frontend = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(
            encoding="utf-8")
        self.assertNotIn('id="cfgFc2LatestPages"', frontend)
        self.assertNotIn("getElementById('cfgFc2LatestPages')", frontend)
        self.assertEqual(DEFAULT_CONFIG["fc2_latest_pages"], 1)

    def test_settings_describe_current_archive_and_actor_sync_behavior(self):
        frontend = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn("归档目录/YYYYMM/所选文件夹名/", frontend)
        self.assertIn("仅从当前影片 People 关联取得 Person ID", frontend)
        self.assertIn("不枚举全局人物库", frontend)
        self.assertIn("影片首轮头像任务不请求需要过盾的 JavDB", frontend)

    def test_sukebei_is_default_resource_source(self):
        self.assertFalse(DEFAULT_CONFIG["jackett_enabled"])
        paths = {route.path for route in main.app.routes}
        self.assertIn("/api/resources/search", paths)
        self.assertIn("/api/jackett/search", paths)

    def test_all_actors_folder_name(self):
        name = library._archive_folder_name(
            "ABC-123", "", "", [{"name": "ActorA"}, {"name": "ActorB"}],
            {"scrape_folder_naming": "code_actor", "scrape_folder_actor_mode": "all"})
        self.assertEqual(name, "ABC-123 ActorA ActorB")

    def test_actor_only_folder_name_caps_all_actors_at_seven(self):
        actors = [{"name": f"Actor{i}"} for i in range(1, 10)]
        name = library._archive_folder_name(
            "ABC-123", "", "", actors,
            {"scrape_folder_naming": "actor", "scrape_folder_actor_mode": "all"})
        self.assertEqual(name, "Actor1 Actor2 Actor3 Actor4 Actor5 Actor6 Actor7")
        self.assertNotIn("Actor8", name)

    def test_actor_only_folder_name_falls_back_to_code_when_cast_missing(self):
        name = library._archive_folder_name(
            "ABC-123", "", "", [], {"scrape_folder_naming": "actor"})
        self.assertEqual(name, "ABC-123")

    def test_actor_only_archive_subfolder_name(self):
        self.assertEqual(library._archive_actor_subfolder_name(
            "ABC-123", "Original title", "中文标题",
            {"scrape_actor_subfolder_naming": "code"}), "ABC-123")
        self.assertEqual(library._archive_actor_subfolder_name(
            "ABC-123", "Original title", "中文标题",
            {"scrape_actor_subfolder_naming": "code_title",
             "scrape_folder_title_translate": True}), "ABC-123 中文标题")

    def test_jacket_artwork_mode_requires_confirmed_horizontal_cover(self):
        movie = {
            "source": "JavBus",
            "cover": "https://www.javbus.com/imgs/cover/rrj_b.jpg",
            "samples": [],
        }
        self.assertTrue(library._use_jacket_artwork(
            {"scrape_jacket_artwork_enabled": True}, movie, movie["cover"]))
        self.assertFalse(library._use_jacket_artwork(
            {"scrape_jacket_artwork_enabled": False}, movie, movie["cover"]))

    def test_one_valid_javbus_cover_always_creates_poster_and_fanart(self):
        cover_url = "https://www.javbus.com/imgs/cover/rrj_b.jpg"
        sample_url = "https://samples.example/unavailable.jpg"
        source = BytesIO()
        Image.new("RGB", (750, 500), "blue").save(source, format="JPEG")
        cover_bytes = source.getvalue()

        async def fetch(url, _proxy):
            return cover_bytes if url == cover_url else None

        movie = {
            "code": "SKY-062", "title": "SKY-062 スカイエンジェル Vol.32",
            "source": "JavBus", "poster_source": "javbus", "cover": cover_url,
            "samples": [sample_url], "actors": [{"name": "菅野亜梨沙"}],
            "url": "https://www.javbus.com/SKY-062", "detail_loaded": True,
        }
        for crop_enabled in (False, True):
            with self.subTest(crop_enabled=crop_enabled), tempfile.TemporaryDirectory() as raw:
                video = Path(raw) / "SKY-062.avi"
                video.write_bytes(b"video")
                config = {
                    "sources": ["javbus", "javdb"],
                    "scrape_translate_enabled": False,
                    "scrape_jacket_artwork_enabled": crop_enabled,
                    "scrape_actor_images_enabled": False,
                    "emby_actor_sync_enabled": False,
                }
                with mock.patch.object(intake, "resolve_for_file",
                                       mock.AsyncMock(return_value=(None, None))), \
                        mock.patch.object(library, "_resolve_code",
                                          mock.AsyncMock(return_value="SKY-062")), \
                        mock.patch.object(library, "search_source_status",
                                          mock.AsyncMock(return_value=([dict(movie)], "ok"))), \
                        mock.patch.object(library, "_fetch_cover", side_effect=fetch):
                    result = asyncio.run(library._scrape_one(str(video), False, config))
                self.assertTrue(result["success"], result.get("error"))
                poster = Path(raw) / "poster.jpg"
                fanart = Path(raw) / "fanart.jpg"
                self.assertTrue(poster.exists())
                self.assertTrue(fanart.exists())
                self.assertEqual(fanart.read_bytes(), cover_bytes)
                with Image.open(poster) as image:
                    self.assertEqual(image.size, (398, 500) if crop_enabled else (750, 500))

    def test_direct_fc2_watch_scrape_uses_dedicated_source(self):
        self.assertEqual(library._code_from_name("FC2PPV1234567"),
                         "FC2-PPV-1234567")
        self.assertEqual(library._code_from_name("FC2-1234567"),
                         "FC2-PPV-1234567")
        source = BytesIO()
        Image.new("RGB", (1200, 800), "blue").save(source, format="JPEG")
        cover_bytes = source.getvalue()
        searched = []

        async def source_search(code, _mode, source_name, **_kwargs):
            searched.append(source_name)
            if source_name == "fc2":
                return ([{
                    "code": code, "title": f"{code} Amateur Movie",
                    "source": "FC2", "poster_source": "fc2",
                    "cover": "https://fourhoi.com/fc2-ppv-1234567/cover-n.jpg",
                    "url": "https://fc2ppvdb.com/articles/1234567",
                    "detail_loaded": True, "actors": [], "samples": [],
                }], "ok")
            return ([], "ok")

        with tempfile.TemporaryDirectory() as raw:
            video = Path(raw) / "FC2-PPV-1234567.mp4"
            video.write_bytes(b"video")
            config = {
                # FC2 is intentionally absent from homepage/search sources.
                "sources": ["javbus", "javdb"],
                "scrape_translate_enabled": False,
                "scrape_jacket_artwork_enabled": False,
                "scrape_actor_images_enabled": False,
                "emby_actor_sync_enabled": False,
            }
            with mock.patch.object(intake, "resolve_for_file",
                                   mock.AsyncMock(return_value=(None, None))), \
                    mock.patch.object(library, "search_source_status",
                                      side_effect=source_search), \
                    mock.patch.object(library, "_fetch_cover",
                                      mock.AsyncMock(return_value=cover_bytes)):
                result = asyncio.run(library._scrape_one(str(video), False, config))
            self.assertTrue((Path(raw) / "poster.jpg").exists())
            self.assertTrue((Path(raw) / "fanart.jpg").exists())
        self.assertTrue(result["success"], result.get("error"))
        self.assertEqual(searched, ["fc2"])

    def test_direct_normal_uncensored_code_reaches_enabled_avsox(self):
        source = BytesIO()
        Image.new("RGB", (1200, 800), "green").save(source, format="JPEG")
        cover_bytes = source.getvalue()
        searched = []

        async def source_search(code, _mode, source_name, **_kwargs):
            searched.append(source_name)
            if source_name == "avsox":
                return ([{
                    "code": code, "title": f"{code} 無碼作品",
                    "source": "AVSOX", "poster_source": "avsox",
                    "cover": "https://avsox.example/cover.jpg",
                    "url": "https://avsox.example/movie/061326_01",
                    "detail_loaded": True, "actors": [], "samples": [],
                }], "ok")
            return ([], "ok")

        with tempfile.TemporaryDirectory() as raw:
            video = Path(raw) / "061326_01.mp4"
            video.write_bytes(b"video")
            config = {
                "sources": ["javbus", "avsox"],
                "scrape_translate_enabled": False,
                "scrape_jacket_artwork_enabled": False,
                "scrape_actor_images_enabled": False,
                "emby_actor_sync_enabled": False,
            }
            with mock.patch.object(intake, "resolve_for_file",
                                   mock.AsyncMock(return_value=(None, None))), \
                    mock.patch.object(library, "_resolve_code",
                                      mock.AsyncMock(return_value="061326_01")), \
                    mock.patch.object(library, "search_source_status",
                                      side_effect=source_search), \
                    mock.patch.object(library, "_fetch_cover",
                                      mock.AsyncMock(return_value=cover_bytes)):
                result = asyncio.run(library._scrape_one(str(video), False, config))
        self.assertTrue(result["success"], result.get("error"))
        self.assertEqual(searched, ["javbus", "avsox"])

    def test_pushed_uncensored_cover_is_not_replaced_by_javbus(self):
        source = BytesIO()
        Image.new("RGB", (1200, 800), "purple").save(source, format="JPEG")
        cover_bytes = source.getvalue()
        pushed = {
            "code": "HEYZO-1234", "title": "HEYZO-1234 Original title",
            "source": "AVSOX", "poster_source": "avsox",
            "cover": "https://avsox.example/heyzo-1234.jpg",
            "url": "https://avsox.example/movie/heyzo-1234",
            "detail_loaded": True, "actors": [], "samples": ["https://wrong/sample.jpg"],
        }
        with tempfile.TemporaryDirectory() as raw:
            video = Path(raw) / "HEYZO-1234.mp4"
            video.write_bytes(b"video")
            config = {
                "sources": ["javbus", "avsox"],
                "scrape_translate_enabled": False,
                "scrape_jacket_artwork_enabled": False,
                "scrape_actor_images_enabled": False,
                "emby_actor_sync_enabled": False,
            }
            with mock.patch.object(intake, "resolve_for_file",
                                   mock.AsyncMock(return_value=("hash", pushed))), \
                    mock.patch.object(library, "search",
                                      mock.AsyncMock(side_effect=AssertionError(
                                          "pushed cover must not be replaced by a general search"))), \
                    mock.patch.object(library, "_fetch_cover",
                                      mock.AsyncMock(return_value=cover_bytes)):
                result = asyncio.run(library._scrape_one(str(video), False, config))
        self.assertTrue(result["success"], result.get("error"))

    def test_failed_scrape_stale_nfo_is_rewritten_with_current_translation(self):
        cover_url = "https://www.javbus.com/imgs/cover/rrj_b.jpg"
        source = BytesIO()
        Image.new("RGB", (750, 500), "blue").save(source, format="JPEG")
        cover_bytes = source.getvalue()
        movie = {
            "code": "SKY-062", "title": "SKY-062 スカイエンジェル Vol.32",
            "source": "JavBus", "poster_source": "javbus", "cover": cover_url,
            "samples": [], "actors": [{"name": "菅野亜梨沙"}],
            "url": "https://www.javbus.com/SKY-062",
            "detail_loaded": True,
        }
        with tempfile.TemporaryDirectory() as raw:
            video = Path(raw) / "SKY-062.avi"
            video.write_bytes(b"video")
            nfo = Path(raw) / "SKY-062.nfo"
            nfo.write_text(
                "<movie><title>SKY-062 スカイエンジェル Vol.32</title></movie>",
                encoding="utf-8")
            config = {
                "sources": ["javbus", "javdb"],
                "scrape_translate_enabled": True,
                "default_translate_provider": "baidu",
                "scrape_jacket_artwork_enabled": False,
                "scrape_actor_images_enabled": False,
                "emby_actor_sync_enabled": False,
            }
            with mock.patch.object(intake, "resolve_for_file",
                                   mock.AsyncMock(return_value=(None, None))), \
                    mock.patch.object(library, "_resolve_code",
                                      mock.AsyncMock(return_value="SKY-062")), \
                    mock.patch.object(library, "search_source_status",
                                      mock.AsyncMock(return_value=([dict(movie)], "ok"))), \
                    mock.patch.object(library, "_fetch_cover",
                                      mock.AsyncMock(return_value=cover_bytes)), \
                    mock.patch.object(library, "translate", mock.AsyncMock(return_value={
                        "success": True, "result": "天空天使 Vol.32", "provider": "baidu"})):
                result = asyncio.run(library._scrape_one(str(video), False, config))
            written = nfo.read_text(encoding="utf-8")
        self.assertTrue(result["success"], result.get("error"))
        self.assertIn("<title>SKY-062 天空天使 Vol.32</title>", written)
        self.assertEqual(library.ET.fromstring(written).findtext("title"),
                         "SKY-062 天空天使 Vol.32")

    def test_completed_task_repairs_only_stale_japanese_nfo_titles(self):
        original_tasks = library._tasks
        original_loaded = library._tasks_loaded
        original_checked = set(library._nfo_title_repair_checked)
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            watch = root / "watch"
            archive = root / "archive" / "SKY-062"
            stage = watch / "SKY-062"
            watch.mkdir()
            archive.mkdir(parents=True)
            stage.mkdir()
            video = watch / "Arisa Kanno - Sky Angel (SKY-062).avi"
            video.write_bytes(b"video")
            old_nfo = """<movie><title>SKY-062 スカイエンジェル</title>
              <originaltitle>SKY-062 スカイエンジェル</originaltitle>
              <uniqueid type="num">SKY-062</uniqueid></movie>"""
            source_nfo = stage / f"{video.stem}.nfo"
            archived_nfo = archive / f"{video.stem}.nfo"
            archived_video = archive / video.name
            source_nfo.write_text(old_nfo, encoding="utf-8")
            archived_nfo.write_text(old_nfo, encoding="utf-8")
            archived_video.write_bytes(b"video")
            task = {
                "code": "SKY-062", "filepath": str(video), "status": "success",
                "record": {"code": "SKY-062", "title_zh": "SKY-062 天空天使",
                           "target_dir": str(archive)},
            }
            library._tasks = {library._task_storage_key("SKY-062", str(video)): task}
            library._tasks_loaded = True
            library._nfo_title_repair_checked.clear()
            try:
                changed = library._repair_recorded_nfo_title(video, {
                    "scrape_watch_dir": str(watch), "scrape_translate_enabled": True,
                    "scrape_organize_enabled": True,
                    "scrape_video_rename_enabled": True})
                second = library._repair_recorded_nfo_title(video, {
                    "scrape_watch_dir": str(watch), "scrape_translate_enabled": True,
                    "scrape_organize_enabled": True,
                    "scrape_video_rename_enabled": True})
            finally:
                library._tasks = original_tasks
                library._tasks_loaded = original_loaded
                library._nfo_title_repair_checked.clear()
                library._nfo_title_repair_checked.update(original_checked)
            repaired_archive_nfo = archive / "SKY-062.nfo"
            for nfo in (source_nfo, repaired_archive_nfo):
                tree = library.ET.parse(nfo)
                self.assertEqual(tree.findtext("title"), "SKY-062 天空天使")
                self.assertEqual(tree.findtext("originaltitle"),
                                 "SKY-062 スカイエンジェル")
            self.assertFalse(archived_video.exists())
            self.assertTrue((archive / "SKY-062.avi").exists())
            self.assertFalse(archived_nfo.exists())
        self.assertCountEqual(changed, [stage, archive])
        self.assertEqual(second, [])

    def test_settings_save_does_not_refresh_monitor_twice(self):
        frontend = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(
            encoding="utf-8")
        save_body = frontend.split("async function saveSettings", 1)[1].split(
            "// ══════════════════════════════════════════\n// UTILS", 1)[0]
        self.assertNotIn("/api/library/scrape/monitor/refresh", save_body)

    def test_title_and_actor_folder_name(self):
        name = library._archive_folder_name(
            "ABC-123", "A Title", "中文标题", [{"name": "ActorA"}],
            {"scrape_folder_naming": "code_title_actor",
             "scrape_folder_title_translate": True,
             "scrape_folder_actor_mode": "first"})
        self.assertEqual(name, "ABC-123 中文标题 ActorA")

    def test_title_translation_never_changes_japanese_actor_name(self):
        name = library._archive_folder_name(
            "ABC-123", "元のタイトル", "中文标题", [{"name": "葵つかさ"}],
            {"scrape_folder_naming": "code_title_actor",
             "scrape_folder_title_translate": True,
             "scrape_folder_actor_mode": "first"})
        self.assertEqual(name, "ABC-123 中文标题 葵つかさ")
        self.assertIn("葵つかさ", name)

    def test_long_title_uses_last_sentence_boundary_and_keeps_actor(self):
        config = {"scrape_folder_naming": "code_title_actor",
                  "scrape_folder_title_translate": True,
                  "scrape_folder_actor_mode": "first"}
        with mock.patch.object(library, "_folder_name_limit", return_value=25):
            name = library._archive_folder_name(
                "ABC-123", "", "第一段。第二段。第三段很长很长", [{"name": "ActorA"}], config)
        self.assertLessEqual(len(name), 42)
        self.assertIn("...", name)
        self.assertTrue(name.endswith("ActorA"))

    def test_long_title_falls_back_to_comma_then_character_cut(self):
        config = {"scrape_folder_naming": "code_title",
                  "scrape_folder_title_translate": True}
        with mock.patch.object(library, "_folder_name_limit", return_value=15):
            comma = library._archive_folder_name("ABC-123", "", "一,二,三,四,五,六", [], config)
            plain = library._archive_folder_name("ABC-123", "", "abcdefghijklmnopqrstuv", [], config)
        self.assertLessEqual(len(comma), 20)
        self.assertIn("...", comma)
        self.assertEqual(len(plain), 15)
        self.assertTrue(plain.endswith("..."))

    def test_archive_folder_limit_is_utf8_bytes_and_has_synology_headroom(self):
        name = library._archive_folder_name(
            "ABC-123", "", "很长的中文标题" * 30, [],
            {"scrape_folder_naming": "code_title",
             "scrape_folder_title_translate": True})
        self.assertLessEqual(len(name.encode("utf-8")), 180)
        self.assertLessEqual(library._folder_name_limit(), 180)

    def test_archive_transfer_same_path_never_deletes_movie(self):
        with tempfile.TemporaryDirectory() as raw:
            movie = Path(raw) / "ABC-123.mp4"
            movie.write_bytes(b"movie")
            self.assertTrue(library._transfer(movie, movie, "move"))
            self.assertEqual(movie.read_bytes(), b"movie")

    def test_transfer_modes_preserve_expected_source_state(self):
        for mode in ("hardlink", "copy", "move"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                src = root / "source.mp4"
                dst = root / "archive" / "movie.mp4"
                dst.parent.mkdir()
                src.write_bytes(b"complete movie bytes")
                self.assertTrue(library._transfer(src, dst, mode))
                self.assertEqual(dst.read_bytes(), b"complete movie bytes")
                self.assertEqual(src.exists(), mode != "move")
                if mode == "hardlink":
                    self.assertEqual(src.stat().st_ino, dst.stat().st_ino)

    def test_transfer_never_overwrites_existing_target(self):
        for mode in ("hardlink", "copy", "move"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                src = root / "source.mp4"
                dst = root / "archive.mp4"
                src.write_bytes(b"new movie")
                dst.write_bytes(b"existing movie")
                self.assertFalse(library._transfer(src, dst, mode))
                self.assertEqual(src.read_bytes(), b"new movie")
                self.assertEqual(dst.read_bytes(), b"existing movie")

    def test_archive_modes_only_rename_destination_and_move_only_removes_source(self):
        for mode in ("hardlink", "copy", "move"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                source = root / "downloads" / "torrent"
                output = root / "archive"
                source.mkdir(parents=True)
                original = source / "site-ad.ABC-123.1080P.MKV"
                original.write_bytes(b"movie data")
                result = library._archive_file(
                    original, str(output), "ABC-123", mode=mode, rename=True,
                    watch_dir=str(root / "downloads"), folder_name="ABC-123",
                    by_month=False)
                archived = output / "ABC-123" / "ABC-123.mkv"
                self.assertTrue(result["archived"])
                self.assertEqual(archived.read_bytes(), b"movie data")
                self.assertEqual(original.exists(), mode != "move")
                self.assertEqual(result["moved_original"], mode == "move")

    def test_organize_off_preserves_original_filename_in_archive(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "downloads"
            source.mkdir()
            original = source / "Original Name [ABC-123].MP4"
            original.write_bytes(b"movie")
            result = library._archive_file(
                original, str(root / "archive"), "ABC-123", mode="copy",
                rename=False, folder_name="ABC-123", by_month=False)
            self.assertTrue(result["archived"])
            self.assertTrue((root / "archive" / "ABC-123" / original.name).exists())
            self.assertEqual(original.name, "Original Name [ABC-123].MP4")

    def test_flat_watch_videos_use_code_sidecar_folders(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "downloads"
            output = root / "archive"
            source.mkdir()
            first = source / "ABC-001.mp4"
            second = source / "ABC-002.mp4"
            first.write_bytes(b"first movie")
            second.write_bytes(b"second movie")

            config = {"scrape_watch_dir": str(source)}
            first_stage = library._flat_sidecar_dir(first, "ABC-001", config)
            second_stage = library._flat_sidecar_dir(second, "ABC-002", config)
            self.assertEqual(first_stage, source / "ABC-001")
            self.assertEqual(second_stage, source / "ABC-002")
            first_stage.mkdir()
            second_stage.mkdir()
            (first_stage / "ABC-001.nfo").write_text("first nfo", encoding="utf-8")
            (second_stage / "ABC-002.nfo").write_text("second nfo", encoding="utf-8")
            (first_stage / "poster.jpg").write_bytes(b"first poster")
            (first_stage / "fanart.jpg").write_bytes(b"first fanart")
            (second_stage / "poster.jpg").write_bytes(b"second poster")
            (second_stage / "fanart.jpg").write_bytes(b"second fanart")

            # A stale canonical image in the flat source directory must not
            # satisfy the per-video sidecar check.
            (source / "poster.jpg").write_bytes(b"stale shared poster")
            (source / "fanart.jpg").write_bytes(b"stale shared fanart")
            status = library._get_file_status(second, "ABC-002", second_stage)
            self.assertTrue(status["has_nfo"])
            self.assertTrue(status["has_poster"])
            self.assertTrue(status["has_fanart"])

            first_result = library._archive_file(
                first, str(output), "ABC-001", mode="hardlink", rename=True,
                folder_name="ABC-001", by_month=False, sidecar_dir=first_stage)
            second_result = library._archive_file(
                second, str(output), "ABC-002", mode="hardlink", rename=True,
                folder_name="ABC-002", by_month=False, sidecar_dir=second_stage)
            self.assertTrue(first_result["archived"])
            self.assertTrue(second_result["archived"])
            self.assertEqual(
                (output / "ABC-001" / "poster.jpg").read_bytes(), b"first poster")
            self.assertEqual(
                (output / "ABC-002" / "poster.jpg").read_bytes(), b"second poster")
            self.assertEqual(
                (output / "ABC-001" / "fanart.jpg").read_bytes(), b"first fanart")
            self.assertEqual(
                (output / "ABC-002" / "fanart.jpg").read_bytes(), b"second fanart")

            nested = source / "nested" / "ABC-003.mp4"
            nested.parent.mkdir()
            nested.write_bytes(b"nested movie")
            self.assertEqual(
                library._flat_sidecar_dir(nested, "ABC-003", config),
                nested.parent / ".jav-search-sidecars" / "ABC-003")

    def test_nested_mixed_movie_folder_never_reuses_shared_artwork(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            watch = root / "downloads"
            batch = watch / "mixed-batch"
            output = root / "archive"
            batch.mkdir(parents=True)
            first = batch / "OAE-212.mp4"
            second = batch / "SSIS-484.mp4"
            first.write_bytes(b"first movie")
            second.write_bytes(b"second movie")
            config = {"scrape_watch_dir": str(watch)}
            first_stage = library._flat_sidecar_dir(first, "OAE-212", config)
            second_stage = library._flat_sidecar_dir(second, "SSIS-484", config)
            self.assertNotEqual(first_stage, second_stage)
            for stage, code, marker in (
                    (first_stage, "OAE-212", b"oae"),
                    (second_stage, "SSIS-484", b"ssis")):
                stage.mkdir(parents=True)
                (stage / f"{code}.nfo").write_text("<movie/>", encoding="utf-8")
                (stage / "poster.jpg").write_bytes(marker + b" poster")
                (stage / "fanart.jpg").write_bytes(marker + b" fanart")
            (batch / "poster.jpg").write_bytes(b"stale shared poster")
            (batch / "fanart.jpg").write_bytes(b"stale shared fanart")

            for video, code, stage, marker in (
                    (first, "OAE-212", first_stage, b"oae"),
                    (second, "SSIS-484", second_stage, b"ssis")):
                result = library._archive_file(
                    video, str(output), code, mode="hardlink", rename=True,
                    folder_name=code, by_month=False, sidecar_dir=stage)
                self.assertTrue(result["archived"])
                self.assertEqual((output / code / "poster.jpg").read_bytes(), marker + b" poster")
                self.assertEqual((output / code / "fanart.jpg").read_bytes(), marker + b" fanart")

    def test_failed_main_scrape_never_calls_archive_even_when_legacy_option_is_on(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            video = root / "downloads" / "ABC-123.mp4"
            video.parent.mkdir()
            video.write_bytes(b"source movie")
            failed = {"success": False, "code": "ABC-123",
                      "error": "poster 未创建", "filepath": str(video)}
            with mock.patch.object(library, "_scrape_one", mock.AsyncMock(return_value=failed)), \
                    mock.patch.object(library, "_archive_file") as archive_mock:
                result = asyncio.run(library._process_completed_file(video, {
                    "scrape_output_dir": str(root / "archive"),
                    "scrape_watch_dir": str(video.parent),
                    "scrape_meta_enabled": True, "scrape_organize_enabled": True,
                    "archive_enabled": True, "scrape_move_on_fail": True,
                }))
            archive_mock.assert_not_called()
            self.assertTrue(video.exists())
            self.assertFalse(result["scrape_ok"])
            self.assertIn("保留", result["note"])

    def test_process_completed_file_passes_enabled_video_rename_to_archive(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            video = root / "downloads" / "Arisa Kanno - Sky Angel (SKY-062).avi"
            video.parent.mkdir()
            video.write_bytes(b"source movie")
            scraped = {
                "success": True, "code": "SKY-062", "filepath": str(video),
                "title_original": "スカイエンジェル", "folder_title": "天空天使",
                "title_zh": "SKY-062 天空天使", "actors": [],
                "sidecar_dir": str(video.parent / "SKY-062"),
            }
            archived = {"archived": True, "moved_original": False,
                        "target_dir": str(root / "archive" / "SKY-062"),
                        "files": ["SKY-062.avi"]}
            with mock.patch.object(library, "_scrape_one",
                                   mock.AsyncMock(return_value=scraped)), \
                    mock.patch.object(library, "_archive_file",
                                      return_value=archived) as archive_mock:
                result = asyncio.run(library._process_completed_file(video, {
                    "scrape_output_dir": str(root / "archive"),
                    "scrape_watch_dir": str(video.parent),
                    "scrape_meta_enabled": True,
                    "scrape_organize_enabled": True,
                    "scrape_video_rename_enabled": True,
                    "archive_enabled": True,
                    "archive_mode": "hardlink",
                    "archive_by_month": False,
                    "scrape_folder_naming": "code",
                }))
            self.assertTrue(result["moved"])
            self.assertTrue(archive_mock.call_args.kwargs["rename"])

    def test_incomplete_archive_transaction_rolls_back_video_and_keeps_source(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            watch = root / "downloads"
            stage = watch / "ABC-123"
            video = watch / "ABC-123.mp4"
            stage.mkdir(parents=True)
            video.write_bytes(b"source movie")
            (stage / "ABC-123.nfo").write_text("<movie/>", encoding="utf-8")
            (stage / "poster.jpg").write_bytes(b"poster")
            result = library._archive_file(
                video, str(root / "archive"), "ABC-123", mode="hardlink",
                rename=True, folder_name="ABC-123", by_month=False,
                sidecar_dir=stage, require_sidecars=True)
            self.assertFalse(result["archived"])
            self.assertTrue(video.exists())
            self.assertFalse((root / "archive" / "ABC-123" / "ABC-123.mp4").exists())

    def test_failed_copy_cleans_partial_target_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            src = root / "source.mp4"
            dst = root / "archive.mp4"
            src.write_bytes(b"complete movie")

            def partial_then_fail(_src, tmp):
                Path(tmp).write_bytes(b"partial")
                raise OSError("disk full")

            with mock.patch.object(library.shutil, "copy2", side_effect=partial_then_fail):
                self.assertFalse(library._transfer(src, dst, "copy"))
            self.assertEqual(src.read_bytes(), b"complete movie")
            self.assertFalse(dst.exists())
            self.assertEqual(list(root.glob("*.tmp")), [])

    def test_move_cross_volume_fallback_lands_before_removing_source(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            src = root / "source.mp4"
            dst = root / "archive.mp4"
            src.write_bytes(b"cross-volume movie")
            original_link = library.os.link
            calls = 0

            def fail_first_link(source, target):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError("cross-device link")
                return original_link(source, target)

            with mock.patch.object(library.os, "link", side_effect=fail_first_link):
                self.assertTrue(library._transfer(src, dst, "move"))
            self.assertFalse(src.exists())
            self.assertEqual(dst.read_bytes(), b"cross-volume movie")

    def test_move_source_unlink_failure_rolls_back_target_and_keeps_source(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            src = root / "source.mp4"
            dst = root / "archive.mp4"
            src.write_bytes(b"movie")
            original_unlink = library.Path.unlink

            locked = PermissionError(13, "file is being used", str(src))
            locked.winerror = 32

            def deny_source_unlink(path, *args, **kwargs):
                if path == src:
                    raise locked
                return original_unlink(path, *args, **kwargs)

            logs = []
            with (mock.patch.object(library.Path, "unlink", autospec=True,
                                    side_effect=deny_source_unlink),
                  mock.patch.object(library, "_log", side_effect=logs.append)):
                self.assertFalse(library._transfer(src, dst, "move"))
            self.assertEqual(src.read_bytes(), b"movie")
            self.assertFalse(dst.exists())
            message = "\n".join(logs)
            self.assertIn("文件被其他程序占用或锁定", message)
            self.assertIn("下载器校验/做种占用", message)
            self.assertIn("winerror=32", message)

    def test_remove_error_diagnosis_distinguishes_readonly_mount(self):
        error = OSError(library.errno.EROFS, "read-only file system")
        reason, action = library._diagnose_source_remove_error(Path("movie.mp4"), error)
        self.assertIn("只读文件系统", reason)
        self.assertIn(":ro", action)

    def test_linux_remove_error_diagnosis_distinguishes_busy_and_stale_nfs(self):
        with mock.patch.object(library.sys, "platform", "linux"):
            reason, action = library._diagnose_source_remove_error(
                Path("movie.mp4"), OSError(library.errno.EBUSY, "busy"))
            self.assertIn("挂载点正忙", reason)
            self.assertIn("NFS/CIFS", action)

            stale = getattr(library.errno, "ESTALE", 116)
            reason, action = library._diagnose_source_remove_error(
                Path("movie.mp4"), OSError(stale, "stale file handle"))
            self.assertIn("句柄已失效", reason)
            self.assertIn("重新挂载", action)

    def test_move_collision_preserves_source_and_existing_archive(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "downloads" / "ABC-123"
            target = root / "archive" / "ABC-123"
            source.mkdir(parents=True)
            target.mkdir(parents=True)
            incoming = source / "ABC-123-CD1.mp4"
            existing = target / "ABC-123-cd1.mp4"
            incoming.write_bytes(b"incoming")
            existing.write_bytes(b"existing")
            result = library._archive_file(
                incoming, str(root / "archive"), "ABC-123", mode="move",
                rename=True, watch_dir=str(root / "downloads"),
                folder_name="ABC-123", by_month=False)
            self.assertFalse(result["archived"])
            self.assertEqual(incoming.read_bytes(), b"incoming")
            self.assertEqual(existing.read_bytes(), b"existing")

    def test_move_multipart_cleanup_waits_until_every_video_is_archived(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            watch = root / "downloads"
            source = watch / "ABC-123"
            output = root / "archive"
            source.mkdir(parents=True)
            cd1 = source / "ABC-123-CD1.mp4"
            cd2 = source / "ABC-123-CD2.mp4"
            cd1.write_bytes(b"part one")
            cd2.write_bytes(b"part two")

            first = library._archive_file(
                cd1, str(output), "ABC-123", mode="move", rename=True,
                watch_dir=str(watch), folder_name="ABC-123", by_month=False)
            self.assertTrue(first["moved_original"])
            library._cleanup_source(source, watch, 1)
            self.assertTrue(source.exists())
            self.assertEqual(cd2.read_bytes(), b"part two")

            second = library._archive_file(
                cd2, str(output), "ABC-123", mode="move", rename=True,
                watch_dir=str(watch), folder_name="ABC-123", by_month=False)
            self.assertTrue(second["moved_original"])
            library._cleanup_source(source, watch, 1)
            self.assertFalse(source.exists())
            self.assertEqual((output / "ABC-123" / "ABC-123-cd1.mp4").read_bytes(), b"part one")
            self.assertEqual((output / "ABC-123" / "ABC-123-CD2.mp4").read_bytes(), b"part two")

    def test_move_multipart_with_original_names_copies_sidecars_to_each_segment(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "downloads"
            output = root / "archive"
            source.mkdir(parents=True)
            cd1 = source / "ABC-123-CD1.avi"
            cd2 = source / "ABC-123-CD2.wmv"
            cd1.write_bytes(b"part one")
            cd2.write_bytes(b"part two")
            (source / "ABC-123.nfo").write_text("<movie/>", encoding="utf-8")
            (source / "ABC-123-poster.jpg").write_bytes(b"poster")
            (source / "ABC-123-fanart.jpg").write_bytes(b"fanart")

            library._archive_file(cd1, str(output), "ABC-123", mode="move",
                                  rename=False, folder_name="ABC-123", by_month=False)
            library._archive_file(cd2, str(output), "ABC-123", mode="move",
                                  rename=False, folder_name="ABC-123", by_month=False)

            target = output / "ABC-123"
            for stem in ("ABC-123-CD1", "ABC-123-CD2"):
                self.assertTrue((target / f"{stem}.nfo").exists())
            self.assertTrue((target / "poster.jpg").exists())
            self.assertTrue((target / "fanart.jpg").exists())

    def test_compact_letter_parts_never_collide_during_archive(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "downloads" / "ATID215"
            output = root / "archive"
            source.mkdir(parents=True)
            part_a = source / "ATID215A.wmv"
            part_b = source / "ATID215B.wmv"
            part_a.write_bytes(b"part a")
            part_b.write_bytes(b"part b")

            for part in (part_a, part_b):
                result = library._archive_file(
                    part, str(output), "ATID-215", mode="move", rename=True,
                    watch_dir=str(root / "downloads"), folder_name="ATID-215",
                    by_month=False)
                self.assertTrue(result["archived"])

            target = output / "ATID-215"
            self.assertEqual((target / "ATID-215-cd1.wmv").read_bytes(), b"part a")
            self.assertEqual((target / "ATID215B.wmv").read_bytes(), b"part b")

    def test_staggered_ambiguous_same_code_video_keeps_original_name_on_collision(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "downloads" / "ABC-123"
            output = root / "archive"
            source.mkdir(parents=True)
            first = source / "ABC-123 main.mp4"
            first.write_bytes(b"first")
            one = library._archive_file(
                first, str(output), "ABC-123", mode="move", rename=True,
                watch_dir=str(root / "downloads"), folder_name="ABC-123",
                by_month=False)
            self.assertTrue(one["archived"])
            self.assertTrue((output / "ABC-123" / "ABC-123.mp4").exists())

            second = source / "ABC-123 alternate.mp4"
            second.write_bytes(b"second")
            two = library._archive_file(
                second, str(output), "ABC-123", mode="move", rename=True,
                watch_dir=str(root / "downloads"), folder_name="ABC-123",
                by_month=False)
            self.assertTrue(two["archived"])
            self.assertEqual(
                (output / "ABC-123" / "ABC-123 alternate.mp4").read_bytes(),
                b"second")

    def test_move_with_organize_off_keeps_original_archive_name(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "downloads"
            source.mkdir()
            original = source / "Original.Name.ABC-123.MP4"
            original.write_bytes(b"movie")
            result = library._archive_file(
                original, str(root / "archive"), "ABC-123", mode="move",
                rename=False, folder_name="ABC-123", by_month=False)
            self.assertTrue(result["moved_original"])
            self.assertFalse(original.exists())
            self.assertEqual(
                (root / "archive" / "ABC-123" / "Original.Name.ABC-123.MP4").read_bytes(),
                b"movie")

    def test_keep_video_name_renames_sidecars_to_original_video_stem(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "downloads"
            source.mkdir()
            original = source / "Original.Name.ABC-123.MP4"
            original.write_bytes(b"movie")
            # The scraper writes sidecars with the recognized code before
            # archiving; they must follow the preserved video name in output.
            (source / "ABC-123.nfo").write_text("<movie/>", encoding="utf-8")
            (source / "ABC-123-poster.jpg").write_bytes(b"poster")
            (source / "ABC-123-fanart.jpg").write_bytes(b"fanart")

            result = library._archive_file(
                original, str(root / "archive"), "ABC-123", mode="move",
                rename=False, folder_name="ABC-123", by_month=False)

            target = root / "archive" / "ABC-123"
            self.assertTrue(result["archived"])
            self.assertTrue((target / "Original.Name.ABC-123.MP4").exists())
            self.assertTrue((target / "Original.Name.ABC-123.nfo").exists())
            self.assertTrue((target / "poster.jpg").exists())
            self.assertTrue((target / "fanart.jpg").exists())
            self.assertFalse((target / "ABC-123.nfo").exists())

    def test_archive_sidecar_sync_repairs_existing_archive_without_touching_video(self):
        with tempfile.TemporaryDirectory() as raw:
            archive = Path(raw) / "archive"
            folder = archive / "ABC-123"
            folder.mkdir(parents=True)
            video = folder / "Original.Name.ABC-123.MP4"
            video.write_bytes(b"movie")
            (folder / "ABC-123.nfo").write_text("<movie/>", encoding="utf-8")
            (folder / "ABC-123-poster.jpg").write_bytes(b"poster")
            (folder / "ABC-123-fanart.jpg").write_bytes(b"fanart")

            changed = library._sync_archive_sidecars(str(archive))

            self.assertEqual(changed, 3)
            self.assertEqual(video.read_bytes(), b"movie")
            self.assertTrue((folder / "Original.Name.ABC-123.nfo").exists())
            self.assertTrue((folder / "poster.jpg").exists())
            self.assertTrue((folder / "fanart.jpg").exists())
            self.assertFalse((folder / "ABC-123.nfo").exists())
            self.assertFalse((folder / "ABC-123-poster.jpg").exists())

    def test_archive_sidecar_sync_rebuilds_poster_for_manually_added_subtitle(self):
        with tempfile.TemporaryDirectory() as raw:
            archive = Path(raw) / "archive"
            folder = archive / "ABC-123"
            folder.mkdir(parents=True)
            video = folder / "ABC-123.mp4"
            video.write_bytes(b"movie")
            (folder / "ABC-123.zh.srt").write_text("1", encoding="utf-8")
            source = Image.new("RGB", (480, 800), "black")
            source.save(folder / "poster.jpg", format="JPEG")

            changed = library._sync_archive_sidecars(str(archive))

            self.assertGreaterEqual(changed, 1)
            with Image.open(folder / "poster.jpg") as poster:
                self.assertEqual(poster.size, (480, 800))
                self.assertNotEqual(poster.getpixel((450, 740)), (0, 0, 0))
            self.assertFalse((folder / "ABC-123-fanart.jpg").exists())

    def test_archive_sidecar_sync_gives_each_segment_its_own_nfo_and_shared_artwork(self):
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw) / "archive" / "ATID-215"
            folder.mkdir(parents=True)
            videos = [folder / "ATID-215-cd1.wmv", folder / "ATID-215-cd2.wmv"]
            for video in videos:
                video.write_bytes(video.name.encode())
            (folder / "ATID-215.nfo").write_text("<movie/>", encoding="utf-8")
            (folder / "ATID-215-poster.jpg").write_bytes(b"poster")
            (folder / "ATID-215-fanart.jpg").write_bytes(b"fanart")

            changed = library._sync_archive_sidecars(str(folder.parent))

            self.assertEqual(changed, 4)
            self.assertTrue((folder / "ATID-215-cd1.nfo").exists())
            self.assertTrue((folder / "ATID-215-cd2.nfo").exists())
            self.assertTrue((folder / "poster.jpg").exists())
            self.assertTrue((folder / "fanart.jpg").exists())
            self.assertFalse((folder / "ATID-215.nfo").exists())
            self.assertFalse((folder / "ATID-215-poster.jpg").exists())
            self.assertFalse((folder / "ATID-215-fanart.jpg").exists())
            self.assertEqual(videos[0].read_bytes(), b"ATID-215-cd1.wmv")

    def test_same_path_move_is_not_reported_as_source_removed(self):
        with tempfile.TemporaryDirectory() as raw:
            output = Path(raw)
            target = output / "ABC-123"
            target.mkdir()
            movie = target / "ABC-123.mp4"
            movie.write_bytes(b"movie")
            result = library._archive_file(
                movie, str(output), "ABC-123", mode="move", rename=True,
                folder_name="ABC-123", by_month=False)
            self.assertTrue(result["archived"])
            self.assertFalse(result["moved_original"])
            self.assertEqual(movie.read_bytes(), b"movie")

    def test_similar_code_folder_is_not_reused(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "source"
            output = root / "output"
            source.mkdir()
            (output / "ABC-1234 Existing").mkdir(parents=True)
            video = source / "ABC-123.mp4"
            video.write_bytes(b"movie")
            result = library._archive_file(
                video, str(output), "ABC-123", mode="copy", rename=True,
                folder_name="ABC-123 New", by_month=False)
            self.assertTrue(result["archived"])
            self.assertEqual(Path(result["target_dir"]).name, "ABC-123 New")
            self.assertTrue((output / "ABC-123 New" / "ABC-123.mp4").exists())

    def test_cleanup_scan_error_preserves_entire_source_folder(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw) / "watch"
            folder = watch / "torrent"
            folder.mkdir(parents=True)
            marker = folder / "important.txt"
            marker.write_text("keep", encoding="utf-8")
            with mock.patch.object(library.Path, "rglob", side_effect=PermissionError("denied")):
                library._cleanup_source(folder, watch, 1)
            self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

    def test_cleanup_preserves_folder_when_any_small_video_remains(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw) / "watch"
            folder = watch / "torrent"
            folder.mkdir(parents=True)
            short_video = folder / "unknown-short.mp4"
            short_video.write_bytes(b"x")
            library._cleanup_source(
                folder, watch, min_bytes=100 * 1024 * 1024,
                keep_bytes=300 * 1024 * 1024)
            self.assertEqual(short_video.read_bytes(), b"x")

    def test_cleanup_preserves_folder_when_unknown_file_remains(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw) / "watch"
            folder = watch / "torrent"
            folder.mkdir(parents=True)
            marker = folder / "download.state"
            marker.write_text("still owned by downloader", encoding="utf-8")
            library._cleanup_source(folder, watch, min_bytes=1)
            self.assertEqual(marker.read_text(encoding="utf-8"),
                             "still owned by downloader")

    def test_destructive_extra_cleanup_defaults_on_but_is_independent(self):
        self.assertTrue(DEFAULT_CONFIG["scrape_delete_extras"])

    def test_extra_cleanup_stays_active_when_video_organizing_is_off(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw) / "watch"
            folder = watch / "ABC-123"
            folder.mkdir(parents=True)
            movie = folder / "ABC-123.mp4"
            extra = folder / "广告.mp4"
            movie.write_bytes(b"main feature")
            extra.write_bytes(b"ad")
            config = {
                "scrape_watch_dir": str(watch),
                "scrape_output_dir": "",
                "scrape_stable_checks": 2,
                "scrape_settle_seconds": 300,
                "scrape_min_size_mb": 1,
                "scrape_keep_size_mb": 300,
                "scrape_organize_enabled": False,
                "scrape_delete_extras": True,
            }
            process = mock.AsyncMock(return_value={"scrape_ok": True, "moved": False})
            snapshot = mock.AsyncMock(return_value=(True, []))
            with mock.patch.object(library, "_download_state_snapshot", new=snapshot), \
                    mock.patch.object(library, "_process_completed_file", process), \
                    mock.patch.object(library.time, "time", return_value=1000):
                asyncio.run(library._scan_once(config))
            with mock.patch.object(library, "_download_state_snapshot",
                                   new=mock.AsyncMock(return_value=(True, []))), \
                    mock.patch.object(library, "_process_completed_file", process), \
                    mock.patch.object(library.time, "time", return_value=1300):
                asyncio.run(library._scan_once(config))
            self.assertTrue(movie.exists())
            self.assertFalse(extra.exists())

    def test_archive_subtree_is_excluded_from_watch_scan(self):
        with tempfile.TemporaryDirectory() as raw:
            watch = Path(raw)
            incoming = watch / "incoming.mp4"
            archived = watch / "jav" / "202608" / "ABC-123" / "ABC-123.mp4"
            incoming.write_bytes(b"incoming")
            archived.parent.mkdir(parents=True)
            archived.write_bytes(b"archived")
            found = list(library._iter_video_files(watch, {watch / "jav"}))
            self.assertEqual(found, [incoming])

    def test_custom_trackers_are_deduplicated(self):
        state = asyncio.run(qbittorrent.ensure_trackers_fresh({
            "public_trackers": "udp://one.test:80/announce\nudp://one.test:80/announce",
            "public_trackers_auto_update": True,
        }))
        self.assertEqual(state["source"], "user")
        self.assertEqual(len(state["list"]), 1)

    def test_actor_image_falls_back_to_movie_folder(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            original = library._download_image

            async def fake_download(url, proxy, referer):
                return b"actor-image"

            library._download_image = fake_download
            try:
                count = asyncio.run(library._save_actor_images(
                    {"actors": [{"name": "ActorA", "avatar": "https://example.test/a.jpg"}]},
                    {"scrape_actor_images_enabled": True, "scrape_actor_images_dir": ""},
                    None, root))
            finally:
                library._download_image = original
            self.assertEqual(count, 1)
            self.assertEqual((root / "actors" / "ActorA.jpg").read_bytes(), b"actor-image")

    def test_missing_actor_avatar_is_merged_by_name(self):
        movie = {"actors": [{"name": "Actor A", "avatar": ""},
                            {"name": "Actor B", "avatar": "https://old.test/b.jpg"}]}
        filled = library._merge_actor_avatars(movie, [
            {"name": "Actor-A", "avatar": "https://new.test/a.jpg"},
            {"name": "Actor B", "avatar": "https://new.test/b.jpg"},
        ])
        self.assertEqual(filled, 1)
        self.assertEqual(movie["actors"][0]["avatar"], "https://new.test/a.jpg")
        self.assertEqual(movie["actors"][1]["avatar"], "https://old.test/b.jpg")

    def test_actor_thumb_can_be_omitted_from_nfo(self):
        movie = {"code": "ABC-123", "actors": [
            {"name": "Actor A", "avatar": "https://example.test/a.jpg"}]}
        with_thumb = library._build_nfo(movie, "ABC-123", "", True)
        without_thumb = library._build_nfo(movie, "ABC-123", "", False)
        self.assertIn("<thumb>https://example.test/a.jpg</thumb>", with_thumb)
        self.assertNotIn("<thumb>", without_thumb)
        self.assertIn("<name>Actor A</name>", without_thumb)

    def test_independent_actor_scraper_adds_missing_nfo_actor(self):
        with tempfile.TemporaryDirectory() as raw:
            nfo = Path(raw) / "ABC-123.nfo"
            nfo.write_text("<movie><uniqueid type='num'>ABC-123</uniqueid></movie>", encoding="utf-8")
            tree, actors, code = actor_scraper._read_nfo(nfo)
            self.assertEqual(code, "ABC-123")
            self.assertEqual(actors, [])
            actor_scraper._write_nfo(nfo, tree, [
                {"name": "Actor A", "avatar": "https://example.test/a.jpg"}], True)
            _, actors, _ = actor_scraper._read_nfo(nfo)
            self.assertEqual(actors[0]["name"], "Actor A")
            self.assertEqual(actors[0]["avatar"], "https://example.test/a.jpg")

    def test_actor_source_priority_filters_unknown_sources(self):
        self.assertEqual(actor_scraper._sources({
            "actor_scrape_sources": ["javdb", "unknown", "javbus"]}),
            ["javbus"])
        self.assertEqual(actor_scraper._sources({
            "actor_scrape_sources": ["avmoo", "avsox", "javbus"]}),
            ["avsox", "javbus"])

    def test_actor_request_interval_is_bounded_and_has_safe_default(self):
        self.assertEqual(actor_scraper._request_interval({}), 2.0)
        self.assertEqual(actor_scraper._request_interval({
            "actor_scrape_interval_seconds": "3.5"}), 3.5)
        self.assertEqual(actor_scraper._request_interval({
            "actor_scrape_interval_seconds": -1}), 0.0)
        self.assertEqual(actor_scraper._request_interval({
            "actor_scrape_interval_seconds": 120}), 60.0)

    def test_actor_code_lookup_stops_after_complete_first_source(self):
        original = actor_scraper._details
        called = []

        async def fake_details(query, mode, source, proxy):
            called.append(source)
            return [{"code": "ABC-123", "actors": [
                {"name": "Actor A", "avatar": "https://example.test/a.jpg"}]}]

        actor_scraper._details = fake_details
        try:
            actors = asyncio.run(actor_scraper._actors_by_code(
                "ABC-123", ["javbus", "avsox"], None, ["Actor A"]))
        finally:
            actor_scraper._details = original
        self.assertEqual(called, ["javbus"])
        self.assertEqual(actors[0]["name"], "Actor A")

    def test_actor_name_lookup_skips_sources_without_portraits(self):
        original = actor_scraper._details
        called = []

        async def fake_details(query, mode, source, proxy):
            called.append(source)
            return []

        actor_scraper._details = fake_details
        try:
            asyncio.run(actor_scraper._avatar_by_name(
                "Actor A", ["avsox", "avmoo", "javdb", "javbus"], None))
        finally:
            actor_scraper._details = original
        self.assertEqual(called, ["javbus"])

    def test_archive_includes_case_insensitive_extras_and_actor_cache(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "source"
            output = root / "output"
            source.mkdir()
            video = source / "san-475.mp4"
            video.write_bytes(b"video")
            (source / "san-475.NFO").write_text("<movie/>", encoding="utf-8")
            (source / "san-475-POSTER.JPG").write_bytes(b"poster")
            (source / "san-475-FANART.JPG").write_bytes(b"fanart")
            actor_dir = source / ".actors"
            actor_dir.mkdir()
            (actor_dir / "ActorA.jpg").write_bytes(b"actor")
            result = library._archive_file(
                video, str(output), "SAN-475", mode="copy", rename=True,
                folder_name="SAN-475 ActorA", by_month=False)
            target = output / "SAN-475 ActorA"
            self.assertTrue(result["archived"])
            self.assertTrue((target / "SAN-475.nfo").exists())
            self.assertTrue((target / "poster.jpg").exists())
            self.assertTrue((target / "fanart.jpg").exists())
            self.assertTrue((target / "actors" / "ActorA.jpg").exists())

    def test_non_fc2_artwork_search_skips_fc2_source(self):
        import scrapers
        original_search = scrapers.search_source_status
        original_enrich = scrapers.enrich
        searched_sources = []

        async def fake_search(_query, _mode, source, **_kwargs):
            searched_sources.append(source)
            return [], "ok"

        async def fake_enrich(*_args, **_kwargs):
            return [None]

        scrapers.search_source_status = fake_search
        scrapers.enrich = fake_enrich
        try:
            asyncio.run(library._backfill_artwork({
                "code": "DLDSS-509", "cover": "https://javbus/poster.jpg",
                "samples": [], "source": "JavBus", "url": "https://javbus/item",
            }, "DLDSS-509", {
                "sources": ["javbus", "javdb", "fc2"],
                "scrape_artwork_fallback_limit": 2,
            }, None))
        finally:
            scrapers.search_source_status = original_search
            scrapers.enrich = original_enrich
        self.assertIn("javdb", searched_sources)
        self.assertNotIn("fc2", searched_sources)

    def test_pending_fanart_is_written_to_exact_archive_folder(self):
        original_file = library._ARTWORK_PENDING_FILE
        original_pending = library._artwork_pending
        original_loaded = library._artwork_pending_loaded
        original_terminal_file = library._ARTWORK_TERMINAL_FILE
        original_terminal = library._artwork_terminal
        original_terminal_loaded = library._artwork_terminal_loaded
        original_backfill = library._backfill_artwork
        original_fetch = library._fetch_cover
        original_notify = actor_scraper.notify_emby_folder
        notified = []
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            target = root / "202608" / "DLDSS-509"
            target.mkdir(parents=True)
            (target / "DLDSS-509-poster.jpg").write_bytes(b"poster")
            library._ARTWORK_PENDING_FILE = root / "pending.json"
            library._artwork_pending = {}
            library._artwork_pending_loaded = True
            library._ARTWORK_TERMINAL_FILE = root / "terminal.json"
            library._artwork_terminal = {}
            library._artwork_terminal_loaded = True

            async def fake_backfill(movie, *_args, **_kwargs):
                movie["samples"] = ["https://source/fanart.jpg"]
                return movie

            async def fake_fetch(*_args, **_kwargs):
                return (b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
                        + (1280).to_bytes(4, "big") + (720).to_bytes(4, "big"))

            async def fake_notify(folder, _config):
                notified.append(folder)
                return {"triggered": True, "message": "ok"}

            library._backfill_artwork = fake_backfill
            library._fetch_cover = fake_fetch
            actor_scraper.notify_emby_folder = fake_notify
            try:
                config = {"scrape_output_dir": str(root),
                          "scrape_artwork_fallback_limit": 2,
                          "emby_actor_sync_enabled": True}
                self.assertTrue(library._queue_artwork_backfill(
                    target, "DLDSS-509", {
                        "cover": "https://source/poster.jpg",
                        "_artwork_pending_sources": ["_download"],
                    }, config))
                library._artwork_pending[str(target)]["next_attempt"] = 0
                result = asyncio.run(library._run_pending_artwork(config))
            finally:
                library._ARTWORK_PENDING_FILE = original_file
                library._artwork_pending = original_pending
                library._artwork_pending_loaded = original_loaded
                library._ARTWORK_TERMINAL_FILE = original_terminal_file
                library._artwork_terminal = original_terminal
                library._artwork_terminal_loaded = original_terminal_loaded
                library._backfill_artwork = original_backfill
                library._fetch_cover = original_fetch
                actor_scraper.notify_emby_folder = original_notify
            self.assertEqual(result, 1)
            self.assertTrue(library._is_fanart_image(
                    (target / "fanart.jpg").read_bytes()))
            self.assertEqual(notified, [target])

    def test_confirmed_no_fanart_does_not_enter_persistent_queue(self):
        original_file = library._ARTWORK_PENDING_FILE
        original_pending = library._artwork_pending
        original_loaded = library._artwork_pending_loaded
        original_terminal_file = library._ARTWORK_TERMINAL_FILE
        original_terminal = library._artwork_terminal
        original_terminal_loaded = library._artwork_terminal_loaded
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            target = root / "DLDSS-509"
            target.mkdir()
            (target / "DLDSS-509-poster.jpg").write_bytes(b"poster")
            library._ARTWORK_PENDING_FILE = root / "pending.json"
            library._artwork_pending = {}
            library._artwork_pending_loaded = True
            library._ARTWORK_TERMINAL_FILE = root / "terminal.json"
            library._artwork_terminal = {}
            library._artwork_terminal_loaded = True
            try:
                queued = library._queue_artwork_backfill(
                    target, "DLDSS-509", {
                        "cover": "https://source/poster.jpg", "samples": [],
                        "_artwork_pending_sources": [],
                    }, {"scrape_artwork_fallback_limit": 2})
                self.assertFalse(queued)
                self.assertEqual(library._artwork_pending, {})
                self.assertIn(str(target), library._artwork_terminal)
                self.assertFalse(library._queue_artwork_backfill(
                    target, "DLDSS-509", None,
                    {"scrape_artwork_fallback_limit": 2}))
                self.assertTrue(library._queue_artwork_backfill(
                    target, "DLDSS-509", None,
                    {"scrape_artwork_fallback_limit": 2,
                     "sources": ["javbus", "javdb", "avsox"]}))
            finally:
                library._ARTWORK_PENDING_FILE = original_file
                library._artwork_pending = original_pending
                library._artwork_pending_loaded = original_loaded
                library._ARTWORK_TERMINAL_FILE = original_terminal_file
                library._artwork_terminal = original_terminal
                library._artwork_terminal_loaded = original_terminal_loaded

    def test_transient_artwork_task_stops_after_three_retries(self):
        original_file = library._ARTWORK_PENDING_FILE
        original_pending = library._artwork_pending
        original_loaded = library._artwork_pending_loaded
        original_terminal_file = library._ARTWORK_TERMINAL_FILE
        original_terminal = library._artwork_terminal
        original_terminal_loaded = library._artwork_terminal_loaded
        original_backfill = library._backfill_artwork
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            target = root / "DLDSS-509"
            target.mkdir()
            (target / "DLDSS-509-poster.jpg").write_bytes(b"poster")
            key = str(target)
            library._ARTWORK_PENDING_FILE = root / "pending.json"
            library._artwork_pending = {key: {
                "target_dir": key, "code": "DLDSS-509", "attempts": 2,
                "next_attempt": 0,
                "movie": {"cover": "https://source/poster.jpg",
                          "_artwork_pending_sources": ["javdb"]},
            }}
            library._artwork_pending_loaded = True
            library._ARTWORK_TERMINAL_FILE = root / "terminal.json"
            library._artwork_terminal = {}
            library._artwork_terminal_loaded = True

            async def still_timeout(movie, *_args, **_kwargs):
                movie["_artwork_pending_sources"] = ["javdb"]
                return movie

            library._backfill_artwork = still_timeout
            try:
                asyncio.run(library._run_pending_artwork({
                    "scrape_output_dir": str(root),
                    "scrape_artwork_fallback_limit": 2,
                }))
                self.assertNotIn(key, library._artwork_pending)
            finally:
                library._ARTWORK_PENDING_FILE = original_file
                library._artwork_pending = original_pending
                library._artwork_pending_loaded = original_loaded
                library._ARTWORK_TERMINAL_FILE = original_terminal_file
                library._artwork_terminal = original_terminal
                library._artwork_terminal_loaded = original_terminal_loaded
                library._backfill_artwork = original_backfill

    def test_archive_index_finds_exact_hardlink_target_folder(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "downloads" / "DLDSS-509.H265.mp4"
            target = root / "archive" / "202608" / "DLDSS-509" / "DLDSS-509.mp4"
            source.parent.mkdir(parents=True)
            target.parent.mkdir(parents=True)
            source.write_bytes(b"video")
            os.link(source, target)
            idx = library._build_archive_index(str(root / "archive"))
            found = library._archived_target_for_source(
                source, source.stat().st_size, "DLDSS-509", idx)
        self.assertEqual(found, target.parent)


class ScrapeLookupParityTests(unittest.TestCase):
    def test_monitor_expands_crowded_code_lookup_once(self):
        rows = [{"code": f"MXGS-{i}", "source": "JavBus"}
                for i in range(1, 60)] + [{"code": "MXGS-713", "source": "JavBus"}]
        limits = []

        async def source_search(_query, _mode, _proxy, limit):
            limits.append(limit)
            return rows[:limit]

        with mock.patch.object(scrapers.javbus, "search_list", side_effect=source_search):
            found, status = asyncio.run(scrapers.search_source_status(
                "MXGS-713", "code", "javbus", max_results=3))
        self.assertEqual(limits, [50, 300])
        self.assertEqual(status, "ok")
        self.assertEqual([row["code"] for row in found], ["MXGS-713"])

    def test_javdb_diagnostics_separate_page_access_from_card_parsing(self):
        html = '<html><title>JavDB</title><a href="/v/new-layout">movie</a></html>'
        with mock.patch.object(javdb, "_fetch_html",
                               mock.AsyncMock(return_value=(html, 200, ""))), \
                mock.patch.object(javdb, "_fs_discover",
                                  mock.AsyncMock(return_value="")), \
                mock.patch.object(javdb, "_probe_exit_ip",
                                  mock.AsyncMock(return_value={})):
            diagnosis = asyncio.run(javdb.diagnose())
            items, status = asyncio.run(javdb.search_list_status(
                "HODV-20489", "code", max_results=50))
        self.assertTrue(diagnosis["reachable"])
        self.assertFalse(diagnosis["parsed"])
        self.assertEqual(diagnosis["http_status"], 200)
        self.assertEqual((items, status), ([], "parse_error"))

    def test_javdb_empty_response_is_retryable_not_a_missing_title(self):
        with mock.patch.object(javdb, "_fetch_html",
                               mock.AsyncMock(return_value=("", 200, ""))):
            items, status = asyncio.run(javdb.search_list_status(
                "HODV-20489", "code", max_results=50))
        self.assertEqual((items, status), ([], "empty_response"))

    def test_monitor_finds_exact_item_beyond_short_source_limit(self):
        rows = [{"code": f"MXGS-{i}", "source": "JavBus"}
                for i in range(1, 8)] + [{"code": "MXGS-713", "source": "JavBus"}]
        limits = []

        async def source_search(_query, _mode, _proxy, limit):
            limits.append(limit)
            return rows[:limit]

        with mock.patch.object(scrapers.javbus, "search_list", side_effect=source_search):
            shown = asyncio.run(scrapers.search("MXGS-713", "code",
                                                sources=["javbus"], max_results=300))
            diagnostics = {}
            found, status = asyncio.run(scrapers.search_source_status(
                "MXGS-713", "code", "javbus", max_results=5,
                diagnostics=diagnostics))
        self.assertEqual([item["code"] for item in shown], ["MXGS-713"])
        self.assertEqual([item["code"] for item in found], ["MXGS-713"])
        self.assertEqual(status, "ok")
        self.assertEqual(diagnostics["raw_count"], 8)
        self.assertEqual(limits, [300, 50])

    def test_javdb_current_cards_and_split_detail_code_scrape_to_artwork(self):
        list_html = '''<a class="box" href="/v/a833R">
            <div class="video-title"><strong>HODV-20489</strong> Example movie</div>
            <img data-src="https://c0.jdbstatic.com/thumbs/a8/a833R.jpg"></a>'''
        detail_html = '''<h2 class="title"><strong>HODV-20489 Example movie</strong></h2>
            <a class="video-cover" href="https://c0.jdbstatic.com/covers/a8/a833R.jpg"></a>
            <nav class="panel movie-panel-info"><div class="panel-block">
            <strong>番號:</strong><span class="value"><a>HODV</a>-20489</span>
            </div></nav>'''
        jpeg = BytesIO()
        Image.new("RGB", (800, 538), "blue").save(jpeg, format="JPEG")

        async def fetch_html(url, *_args, **_kwargs):
            return (detail_html if "/v/" in url else list_html), 200, ""

        self.assertEqual(javdb._parse_list(list_html)[0]["code"], "HODV-20489")
        self.assertEqual(javdb._parse_detail(detail_html, "https://javdb.com/v/a833R")["code"],
                         "HODV-20489")
        with tempfile.TemporaryDirectory() as raw:
            video = Path(raw) / "HODV20489.avi"
            video.write_bytes(b"test video")
            config = {**DEFAULT_CONFIG, "sources": ["javdb"],
                      "scrape_watch_dir": raw, "scrape_translate_enabled": False,
                      "scrape_actor_images_enabled": False, "emby_actor_sync_enabled": False}
            with mock.patch.object(javdb, "_fetch_html", side_effect=fetch_html), \
                    mock.patch.object(library, "_fetch_cover",
                                      mock.AsyncMock(return_value=jpeg.getvalue())), \
                    mock.patch.object(scrapers._detailcache, "get", return_value=None), \
                    mock.patch.object(scrapers._detailcache, "put"):
                result = asyncio.run(library._scrape_one(str(video), False, config))
            sidecars = Path(result["sidecar_dir"]) if result["sidecar_dir"] else Path(raw)
            self.assertTrue(result["success"], result["error"])
            self.assertTrue((sidecars / "HODV20489.nfo").exists())
            self.assertTrue((sidecars / "poster.jpg").exists())
            self.assertTrue((sidecars / "fanart.jpg").exists())
            self.assertTrue(video.exists())

    def test_direct_scrape_uses_valid_thumb_after_stale_full_cover(self):
        full = "https://example.test/broken.jpg"
        thumb = "https://example.test/valid-thumb.jpg"
        jpeg = BytesIO()
        Image.new("RGB", (500, 700), "green").save(jpeg, format="JPEG")
        requested = []
        item = {"code": "HODV-20489", "source": "JavBus", "title": "Example movie",
                "cover": full, "cover_thumb": thumb,
                "url": "https://www.javbus.com/HODV-20489",
                "detail_loaded": True, "actors": [], "samples": []}

        async def fetch(url, _proxy):
            requested.append(url)
            return jpeg.getvalue() if url == thumb else None

        with tempfile.TemporaryDirectory() as raw:
            video = Path(raw) / "HODV20489.avi"
            video.write_bytes(b"test video")
            config = {**DEFAULT_CONFIG, "sources": ["javbus"],
                      "scrape_watch_dir": raw, "scrape_translate_enabled": False,
                      "scrape_actor_images_enabled": False, "emby_actor_sync_enabled": False}
            with mock.patch.object(library, "search_source_status",
                                   mock.AsyncMock(return_value=([item], "ok"))), \
                    mock.patch.object(library, "_fetch_cover", side_effect=fetch):
                result = asyncio.run(library._scrape_one(str(video), False, config))
            sidecars = Path(result["sidecar_dir"]) if result["sidecar_dir"] else Path(raw)
            self.assertTrue(result["success"], result["error"])
            self.assertEqual(requested, [full, thumb])
            self.assertTrue((sidecars / "poster.jpg").exists())
            self.assertTrue((sidecars / "fanart.jpg").exists())

    def test_space_filename_and_bndv_identity_guard(self):
        self.assertEqual(library._code_from_name("MXGS 713"), "MXGS-713")
        self.assertEqual(library._code_from_name("HODV20480-U"), "HODV-20480")
        self.assertIsNone(library._source_item_for_code(
            [{"code": "BNDV-00702"}], "BNDV-702"))

    def test_retry_schedule_is_bounded_and_file_specific(self):
        with tempfile.TemporaryDirectory() as raw:
            video = Path(raw) / "HODV20489.avi"
            video.write_bytes(b"video")
            signature = library._retry_signature(video, video.stat())
            task = {"status": "failed", "failure_kind": "network",
                    "retry_signature": signature, "retry_attempts": 0,
                    "next_retry_at": 1300}
            self.assertFalse(library._retry_due(task, signature, 1299))
            self.assertTrue(library._retry_due(task, signature, 1300))
            self.assertEqual(library._retry_schedule("network", task, 1300), (1, 2200))
            task["retry_attempts"] = 2
            self.assertEqual(library._retry_schedule("network", task, 1300), (3, 0))
            self.assertFalse(library._retry_due({**task, "next_retry_at": 0}, signature, 9999))
            self.assertTrue(library._retry_due(task, "new-file-signature", 1299))
            self.assertFalse(library._retry_due(
                {**task, "failure_kind": "no_match"}, signature, 9999))

    def test_monitor_retries_transient_failure_after_restart_then_succeeds(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            video = root / "HODV20489.avi"
            video.write_bytes(b"test video")
            calls = []

            async def process(*_args, **_kwargs):
                calls.append(len(calls) + 1)
                if len(calls) < 3:
                    return {"file": video.name, "code": "HODV-20489",
                            "scrape_ok": False, "scrape_error": "JavDB:timeout",
                            "failure_kind": "network", "moved": False,
                            "note": "刮削失败，源文件已保留且未规整"}
                return {"file": video.name, "code": "HODV-20489",
                        "scrape_ok": True, "scrape_error": "", "failure_kind": "",
                        "moved": False, "note": "归档已关闭，保留原处"}

            config = {"scrape_watch_dir": raw, "scrape_output_dir": "",
                      "scrape_min_size_mb": 0, "scrape_keep_size_mb": 1,
                      "archive_enabled": False}
            with mock.patch.object(library, "_TASKS_FILE", root / "tasks.json"), \
                    mock.patch.object(library, "_tasks", {}), \
                    mock.patch.object(library, "_tasks_loaded", False), \
                    mock.patch.object(library, "_RETRY_FILE", root / "retries.json"), \
                    mock.patch.object(library, "_retry_states", {}), \
                    mock.patch.object(library, "_retry_loaded", False), \
                    mock.patch.object(library, "_processed", set()), \
                    mock.patch.object(library, "_processed_sig", {}), \
                    mock.patch.object(library, "_processed_loaded", True), \
                    mock.patch.object(library, "_download_state_snapshot",
                                      mock.AsyncMock(return_value=(True, []))), \
                    mock.patch.object(library, "_manual_group_stability",
                                      return_value=(True, 2, 300)), \
                    mock.patch.object(library, "_manual_file_stability",
                                      return_value=(True, 2, 300)), \
                    mock.patch.object(library, "_process_completed_file", side_effect=process):
                for now, expected_calls in ((1000, 1), (1200, 1), (1300, 2),
                                            (2000, 2), (2200, 3), (2300, 3)):
                    # Simulate a process restart before the first scheduled retry.
                    if now == 1200:
                        asyncio.run(library.api_tasks_delete(status="failed"))
                        self.assertFalse(library._tasks)
                        library._tasks.clear()
                        library._tasks_loaded = False
                        library._retry_states.clear()
                        library._retry_loaded = False
                        library._processed.clear()
                    with mock.patch.object(library.time, "time", return_value=now):
                        asyncio.run(library._scan_once(config))
                    self.assertEqual(len(calls), expected_calls)
                task = library._tasks[library._task_storage_key("", str(video))]
                self.assertEqual(task["status"], "success")
                self.assertEqual(task["next_retry_at"], 0)
                self.assertTrue(video.exists())


if __name__ == "__main__":
    unittest.main()
