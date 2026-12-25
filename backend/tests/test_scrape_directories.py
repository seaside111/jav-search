import asyncio
from contextlib import ExitStack
import errno
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config_manager
import library
import main


class CollectionTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.watch, self.output = root / "in", root / "out"
        self.folder = self.watch / "FC2-演员合集"
        self.folder.mkdir(parents=True)
        self.codes = ["FC2-PPV-2643836", "FC2-PPV-2767346", "FC2-PPV-2848093"]
        self.files = [self.folder / f"{code}_4K_60fps.mp4" for code in self.codes]
        for video in self.files:
            video.write_bytes(video.stem.encode())
            video.with_suffix(".mp4.jpg").write_bytes(b"original")
        (self.folder / "preview.gif").write_bytes(b"gif")
        self.config = dict(scrape_watch_dir=str(self.watch), scrape_output_dir=str(self.output),
                           scrape_min_size_mb=0, archive_mode="move", archive_by_month=False,
                           scrape_delete_extras=True, scrape_translate_enabled=False)
        for name in ("_load_processed", "_save_processed", "_load_tasks", "_save_tasks",
                     "_load_retries", "_save_retries", "_record_recent", "_log"):
            stack.enter_context(mock.patch.object(library, name))
        stack.enter_context(mock.patch.multiple(
            library, _size_history={}, _folder_history={}, _processed=set(), _processed_sig={},
            _retry_states={}, _tasks={}, _nfo_title_repair_checked=set()))
        stack.enter_context(mock.patch.object(library, "_download_state_snapshot", return_value=(True, [])))
        self.clock = stack.enter_context(mock.patch.object(library.time, "time", return_value=1000))
        self.fail = set()

        async def scrape(filepath, overwrite, config):
            video = Path(filepath)
            code = library._recognize_code(video, str(self.watch))
            if code in self.fail:
                return dict(success=False, code=code, error="missing", failure_kind="not_found")
            stage = library._flat_sidecar_dir(video, code, config)
            stage.mkdir(parents=True, exist_ok=True)
            for name in (video.stem + ".nfo", "poster.jpg", "fanart.jpg"):
                (stage / name).write_bytes(code.encode())
            return dict(success=True, code=code, sidecar_dir=str(stage))
        stack.enter_context(mock.patch.object(library, "_scrape_one", side_effect=scrape))

    def scan(self, when, force=False):
        self.clock.return_value = when
        return asyncio.run(library._scan_once(self.config, force_retry=force))

    def test_three_fc2_movies_have_independent_archives(self):
        for name in ("actors", ".actors", "extrafanart"):
            shared = self.folder / name
            shared.mkdir()
            (shared / "unrelated.jpg").write_bytes(b"shared")
        (self.folder / "sample.png").write_bytes(b"extra")
        self.assertEqual(self.scan(1000), 0)
        self.assertEqual(self.scan(1300), 3)
        for video, code in zip(self.files, self.codes):
            dest = self.output / code
            self.assertEqual((dest / (code + ".mp4")).read_bytes(), video.stem.encode())
            for name in (code + ".nfo", "poster.jpg", "fanart.jpg"):
                self.assertEqual((dest / name).read_bytes(), code.encode())
            self.assertEqual({p.name for p in dest.iterdir()},
                             {code + ".mp4", code + ".nfo", "poster.jpg", "fanart.jpg"})
            self.assertFalse(video.exists())
            self.assertEqual(video.with_suffix(".mp4.jpg").read_bytes(), b"original")
        self.assertTrue((self.folder / "preview.gif").exists())
        self.assertEqual(len(library._tasks), 3)

    def test_archive_only_uses_current_movie_portraits(self):
        stage = library._flat_sidecar_dir(self.files[0], self.codes[0], self.config)
        portraits = stage / "actors"
        portraits.mkdir(parents=True)
        (portraits / "Actor.jpg").write_bytes(b"local portrait")
        (portraits / "preview.gif").write_bytes(b"animation")
        (portraits / "readme.txt").write_bytes(b"text")
        self.scan(1000)
        self.assertEqual(self.scan(1300), 3)
        target = self.output / self.codes[0] / "actors"
        self.assertEqual(list(target.iterdir()), [target / "Actor.jpg"])
        self.assertEqual((target / "Actor.jpg").read_bytes(), b"local portrait")
        self.assertFalse((self.output / self.codes[1] / "actors").exists())

    def test_unfinished_movie_and_failure_do_not_block_other_codes(self):
        marker = self.files[1].with_suffix(".mp4.!qB")
        marker.touch()
        self.fail.add(self.codes[0])
        self.assertEqual(self.scan(1000), 0)
        self.assertEqual(self.scan(1300), 2)
        self.assertEqual([v.exists() for v in self.files], [True, True, False])
        marker.unlink()
        self.assertEqual(self.scan(1301), 0)
        self.assertEqual(self.scan(1601), 1)
        self.assertFalse(self.files[1].exists())
        self.fail.clear()
        self.assertEqual(self.scan(1602, True), 0)
        self.assertEqual(self.scan(1902, True), 1)
        self.assertEqual(len(list(self.output.rglob("*.mp4"))), 3)

    def test_unknown_marker_blocks_all_and_changing_movie_only_delays_itself(self):
        marker = self.folder / "unknown.tmp"
        marker.touch()
        self.scan(1000)
        self.assertEqual(self.scan(1300), 0)
        marker.unlink()
        self.assertEqual(self.scan(1301), 0)
        self.files[0].write_bytes(b"growing")
        self.assertEqual(self.scan(1601), 2)
        self.assertTrue(self.files[0].exists())

    def test_shared_downloader_task_still_requires_completion(self):
        task = {"name": self.folder.name, "completed": False, "progress": 0.5}
        with mock.patch.object(library, "_download_state_snapshot", return_value=(True, [task])):
            self.assertEqual(self.scan(1000), 0)
            self.assertEqual(self.scan(1600, True), 0)
            task["completed"] = True
            self.assertEqual(self.scan(1601), 3)
        self.assertEqual(len(list(self.output.rglob("*.mp4"))), 3)

    def test_copy_skips_existing_movie_and_repeated_scan(self):
        self.config["archive_mode"] = "copy"
        code = self.codes[0]
        existing = self.output / code / (code + ".mp4")
        existing.parent.mkdir(parents=True)
        existing.write_bytes(self.files[0].read_bytes())
        self.scan(1000)
        self.assertEqual(self.scan(1300), 2)
        self.assertEqual(self.scan(1600), 0)
        self.assertEqual(len(list(self.output.rglob("*.mp4"))), 3)
        self.assertTrue(all(video.exists() for video in self.files))

    def test_nested_collection_preserves_same_code_segments_during_move(self):
        nested = self.folder / "batch"
        nested.mkdir()
        for name in ("ABC-123-CD1", "ABC-123-CD2", "XYZ-456_1080p"):
            (nested / (name + ".mp4")).write_bytes(name.encode())
        self.scan(1000)
        self.assertEqual(self.scan(1300), 6)
        dest = self.output / "ABC-123"
        self.assertEqual({p.name.lower() for p in dest.glob("*.mp4")},
                         {"abc-123-cd1.mp4", "abc-123-cd2.mp4"})
        self.assertTrue((self.output / "XYZ-456" / "XYZ-456.mp4").is_file())

    def test_move_rules_remove_thumbnails_and_only_selected_loose_images(self):
        self.config.update(archive_thumbnail="delete", archive_loose_gif="delete",
                           archive_loose_jpg="delete", archive_subtitle="move")
        for name in ("extra.JPG", "keep.webp", "poster.jpg", "sample-poster.jpg", "XYZ-123.jpg"):
            (self.folder / name).write_bytes(b"image")
        sub = self.files[0].with_suffix(".zh-CN.srt")
        sub.write_bytes(b"caption")
        self.scan(1000)
        self.assertEqual(self.scan(1300), 3)
        self.assertFalse(sub.exists())
        self.assertEqual((self.output / self.codes[0] / (self.codes[0] + ".zh-CN.srt")).read_bytes(), b"caption")
        self.assertEqual({p.name for p in self.folder.iterdir()},
                         {"keep.webp", "poster.jpg", "sample-poster.jpg", "XYZ-123.jpg"})

    def test_failed_movie_preserves_shared_images_and_its_thumbnail(self):
        self.config.update(archive_thumbnail="delete", archive_loose_gif="delete")
        self.fail.add(self.codes[0])
        self.scan(1000)
        self.scan(1300)
        self.assertTrue((self.folder / "preview.gif").is_file())
        self.assertTrue(self.files[0].with_suffix(".mp4.jpg").is_file())
        self.assertFalse(self.files[1].with_suffix(".mp4.jpg").exists())

    def test_non_move_never_removes_images_or_subtitles(self):
        self.config.update(archive_mode="hardlink", archive_thumbnail="move",
                           archive_loose_gif="delete", archive_subtitle="copy")
        sub = self.files[0].with_suffix(".ass")
        sub.write_bytes(b"caption")
        self.scan(1000)
        self.scan(1300)
        self.assertTrue((self.folder / "preview.gif").is_file())
        self.assertTrue(sub.is_file())
        for code, video in zip(self.codes, self.files):
            self.assertTrue(video.with_suffix(".mp4.jpg").is_file())
            self.assertTrue((self.output / code / (code + ".mp4.jpg")).is_file())
        self.assertTrue((self.output / self.codes[0] / (self.codes[0] + ".ass")).is_file())

    def test_clean_empty_download_folder_is_optional(self):
        self.config.update(archive_thumbnail="move", archive_loose_gif="delete", archive_remove_empty=False)
        self.scan(1000)
        self.scan(1300)
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual(len(list(self.output.rglob("*.mp4.jpg"))), 3)

    def test_cleanup_never_removes_loose_watch_root_images(self):
        root_image = self.watch / "holiday.jpg"
        root_image.write_bytes(b"photo")
        target = self.output / "movie.mp4"
        self.output.mkdir()
        target.write_bytes(b"film")
        library._apply_archive_rules(self.watch / "movie.mp4", dict(
            archived=True, moved_original=True, target_dir=str(self.output), video_name=target.name),
            {**self.config, "archive_loose_jpg": "delete"})
        self.assertTrue(root_image.exists())

    def test_manual_archive_rules_and_destination_collision(self):
        self.config.update(archive_thumbnail="move", archive_loose_gif="delete")
        target = self.output / self.codes[0] / (self.codes[0] + ".mp4.jpg")
        target.parent.mkdir(parents=True)
        target.write_bytes(b"existing")
        with mock.patch.object(library, "load_config", return_value=self.config):
            result = asyncio.run(library.api_scrape_single(library.ScrapeRequest(
                filepath=str(self.files[0]), move=True)))
        self.assertTrue(result["moved_original"])
        self.assertEqual(target.read_bytes(), b"existing")
        self.assertEqual(self.files[0].with_suffix(".mp4.jpg").read_bytes(), b"original")
        self.assertTrue((self.folder / "preview.gif").is_file())

    def test_archive_settings_roundtrip(self):
        with mock.patch.object(config_manager, "CONFIG_PATH", self.watch.parent / "settings.json"):
            self.assertEqual(config_manager.load()["archive_thumbnail"], "keep")
            req = main.ConfigUpdateRequest(archive_thumbnail="copy", archive_loose_gif="delete",
                                           archive_remove_empty=False, archive_subtitle="move")
            self.assertTrue(asyncio.run(main.api_set_config(req, refresh_monitor=False))["success"])
            cfg = config_manager.load()
            self.assertEqual(cfg["archive_loose_gif"], "delete")
            self.assertEqual(cfg["archive_thumbnail"], "copy")
            self.assertEqual(cfg["archive_subtitle"], "move")
            self.assertFalse(cfg["archive_remove_empty"])
            with self.assertRaises(ValueError):
                main.ConfigUpdateRequest(archive_subtitle="delete")

    def test_quality_suffixes_and_fc2_separators(self):
        for stem, expected in [("ABC-123_4K_60fps", "ABC-123"), ("XYZ-456_1080p", "XYZ-456"),
                               ("FC22643836_4K", self.codes[0]), ("高清_FC2_PPV_2643836_4K", self.codes[0])]:
            self.assertEqual(library._code_from_name(stem), expected)


class ScrapeDirectoryTests(unittest.TestCase):
    def test_master_switch_defaults_off_and_persists(self):
        with tempfile.TemporaryDirectory() as raw, mock.patch.object(
                config_manager, "CONFIG_PATH", Path(raw) / "settings.json"):
            config = config_manager.load()
            self.assertFalse(library._monitor_should_run(config))
            config["scrape_enabled"] = True
            self.assertTrue(config_manager.save(config))
            self.assertTrue(library._monitor_should_run(config_manager.load()))
            config["scrape_enabled"] = False
            config_manager.save(config)
            self.assertFalse(library._monitor_should_run(config_manager.load()))

    def test_multi_mapping_shared_output_and_validation(self):
        config = {"scrape_multi_enabled": True, "scrape_directory_pairs": [
            {"watch_dir": "/downloads/a", "output_dir": "/archive"},
            {"watch_dir": "/downloads/b", "output_dir": "/archive"}]}
        rows = library._directory_configs(config)
        self.assertEqual([row["scrape_watch_dir"] for row in rows], ["/downloads/a", "/downloads/b"])
        for invalid in [[], [{"watch_dir": "/a", "output_dir": ""}],
                        [{"watch_dir": "/a", "output_dir": "/a"}],
                        [{"watch_dir": "/a", "output_dir": "/out"},
                         {"watch_dir": "/a/nested", "output_dir": "/out"}],
                        [{"watch_dir": "/a", "output_dir": "/out"},
                         {"watch_dir": "/out/nested", "output_dir": "/elsewhere"}]]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                library._directory_configs({**config, "scrape_directory_pairs": invalid})

    def test_multi_scan_passes_own_paths_and_excludes_all_archives(self):
        config = {"scrape_multi_enabled": True, "scrape_directory_pairs": [
            {"watch_dir": "/a", "output_dir": "/a/archive"},
            {"watch_dir": "/b", "output_dir": "/shared"}]}
        with mock.patch.object(library, "_scan_once", mock.AsyncMock(side_effect=[2, 3])) as scan:
            self.assertEqual(asyncio.run(library._scan_serialized(config)), 5)
        calls = scan.await_args_list
        self.assertEqual(calls[0].args[0]["scrape_output_dir"], "/a/archive")
        self.assertEqual(calls[1].args[0]["scrape_watch_dir"], "/b")
        self.assertEqual(calls[0].args[0]["_exclude_outputs"], ["/a/archive", "/shared"])

    def test_force_endpoint_selects_only_requested_mapping(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            a, b = root / "a", root / "b"
            a.mkdir()
            b.mkdir()
            config = {"scrape_multi_enabled": True, "scrape_directory_pairs": [
                {"watch_dir": str(a), "output_dir": str(root / "out")},
                {"watch_dir": str(b), "output_dir": str(root / "out")}]}
            with mock.patch.object(library, "load_config", return_value=config), mock.patch.object(
                    library, "_scan_serialized", mock.AsyncMock(return_value=2)) as scan:
                result = asyncio.run(library.api_run_once(mapping_index=1, force=True))
            selected = scan.await_args.args[0]
            self.assertEqual(selected["scrape_watch_dir"], str(b))
            self.assertFalse(selected["scrape_multi_enabled"])
            self.assertTrue(selected["_force_rescrape"])
            self.assertEqual(result["processed"], 2)

    def test_hardlink_probe_checks_real_paths_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as raw:
            a, b = Path(raw) / "a", Path(raw) / "b"
            a.mkdir()
            b.mkdir()
            self.assertTrue(library._test_hardlink(str(a), str(b))["supported"])
            self.assertEqual(list(a.iterdir()) + list(b.iterdir()), [])
            with mock.patch.object(library.os, "link", side_effect=OSError(errno.EXDEV, "cross-device")):
                result = library._test_hardlink(str(a), str(b))
            self.assertFalse(result["supported"])
            self.assertIn("复制", result["message"])
            self.assertEqual(list(a.iterdir()) + list(b.iterdir()), [])

    def test_force_bypasses_dedupe_but_not_downloading_gate(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            video = root / "ABC-123.mp4"
            video.write_bytes(b"movie")
            config = {"scrape_watch_dir": raw, "scrape_min_size_mb": 0,
                      "_force_rescrape": True, "archive_enabled": False}
            with mock.patch.object(library, "_load_processed"), mock.patch.object(library, "_load_tasks"), \
                    mock.patch.object(library, "_load_retries"), \
                    mock.patch.object(library, "_processed", {str(video)}), \
                    mock.patch.object(library, "_processed_sig", {library._file_sig(video, 5): 1}), \
                    mock.patch.object(library, "_retry_states", {}), \
                    mock.patch.object(library, "_repair_recorded_nfo_title", return_value=[]), \
                    mock.patch.object(library, "_build_archive_index", return_value={"present": True}), \
                    mock.patch.object(library, "_is_already_archived", return_value=True) as dedupe, \
                    mock.patch.object(library, "_task_update"), mock.patch.object(library, "_record_recent"), \
                    mock.patch.object(library, "_set_retry_state"), \
                    mock.patch.object(library, "_download_state_snapshot", mock.AsyncMock(return_value=(True, []))), \
                    mock.patch.object(library, "_file_download_state", return_value=("completed", {"completed": True})), \
                    mock.patch.object(library, "_process_completed_file", mock.AsyncMock(
                        return_value={"scrape_ok": True, "note": "disabled"})) as process:
                self.assertEqual(asyncio.run(library._scan_once(config, force_retry=True)), 1)
                process.assert_awaited_once()
                dedupe.assert_not_called()
                process.reset_mock()
                with mock.patch.object(library, "_file_download_state", return_value=("downloading", {"progress": .5})):
                    self.assertEqual(asyncio.run(library._scan_once(config, force_retry=True)), 0)
                process.assert_not_awaited()
                with mock.patch.object(library, "_file_download_state", return_value=("unmatched", None)), \
                        mock.patch.object(library, "_size_history", {}), \
                        mock.patch.object(library, "_folder_history", {}):
                    self.assertEqual(asyncio.run(library._scan_once(config, force_retry=True)), 0)
                process.assert_not_awaited()
                with mock.patch.object(library, "load_config", return_value={"scrape_enabled": False}):
                    self.assertEqual(asyncio.run(library._scan_once({**config, "_automatic": True})), 0)
                process.assert_not_awaited()

    def test_force_requests_metadata_overwrite(self):
        config = {"scrape_meta_enabled": True, "archive_enabled": False, "_force_rescrape": True}
        with mock.patch.object(library, "_scrape_one", mock.AsyncMock(return_value={"success": True})) as scrape:
            asyncio.run(library._process_completed_file(Path("ABC-123.mp4"), config))
        scrape.assert_awaited_once_with("ABC-123.mp4", overwrite=True, config=config)

    def test_move_preserves_monthly_archive_inside_staging_directory(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            watch, other_watch = root / "downloads", root / "other-downloads"
            video = watch / "ABC-123.mp4"
            stage = watch / "ABC-123"
            archive = stage / "library"
            previous = archive / "202610" / "XYZ-456" / "XYZ-456.mp4"
            previous.parent.mkdir(parents=True)
            previous.write_bytes(b"existing archive")
            other_watch.mkdir()
            video.write_bytes(b"new download")
            for name in ("ABC-123.nfo", "poster.jpg", "fanart.jpg"):
                (stage / name).write_bytes(b"metadata")
            config = {"scrape_multi_enabled": True, "archive_mode": "move",
                      "scrape_directory_pairs": [
                          {"watch_dir": str(watch), "output_dir": str(root / "archive")},
                          {"watch_dir": str(other_watch), "output_dir": str(archive)}]}
            row = library._directory_configs(config)[0]
            self.assertEqual(library._flat_sidecar_dir(video, "ABC-123", row), stage)
            scraped = {"success": True, "code": "ABC-123", "sidecar_dir": str(stage)}
            with mock.patch.object(library, "_scrape_one", mock.AsyncMock(return_value=scraped)):
                result = asyncio.run(library._process_completed_file(video, row))
            self.assertTrue(result["moved"])
            self.assertFalse(video.exists())
            self.assertEqual((Path(result["target_dir"]) / video.name).read_bytes(), b"new download")
            self.assertEqual(previous.read_bytes(), b"existing archive")

    def test_move_preserves_video_already_in_its_final_directory(self):
        with tempfile.TemporaryDirectory() as raw:
            archive = Path(raw) / "archive"
            folder = archive / "ABC-123"
            folder.mkdir(parents=True)
            video = folder / "ABC-123.mp4"
            video.write_bytes(b"archived video")
            result = asyncio.run(library._process_completed_file(video, {
                "scrape_output_dir": str(archive), "archive_mode": "move",
                "archive_by_month": False, "scrape_meta_enabled": False}))
            self.assertTrue(result["moved"])
            self.assertEqual(video.read_bytes(), b"archived video")

    def test_single_archive_uses_matching_directory_instead_of_legacy_output(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            watch, output = root / "watch", root / "output"
            watch.mkdir()
            video = watch / "ABC-123.mp4"
            video.write_bytes(b"download")
            for name in ("ABC-123.nfo", "poster.jpg", "fanart.jpg"):
                (watch / name).write_bytes(b"metadata")
            legacy = root / "legacy"
            config = {"scrape_multi_enabled": True, "scrape_output_dir": str(legacy),
                      "archive_by_month": False, "scrape_directory_pairs": [
                          {"watch_dir": str(watch), "output_dir": str(output)}]}
            scraped = {"success": True, "code": "ABC-123"}
            with mock.patch.object(library, "load_config", return_value=config), \
                    mock.patch.object(library, "_scrape_one", mock.AsyncMock(return_value=scraped)):
                result = asyncio.run(library.api_scrape_single(
                    library.ScrapeRequest(filepath=str(video), move=True)))
            self.assertTrue(result["moved"])
            self.assertEqual((output / "ABC-123" / video.name).read_bytes(), b"download")
            self.assertFalse(legacy.exists())

    def test_force_updates_existing_sidecars_without_duplicate_video(self):
        for mode in ("hardlink", "copy"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                watch, output = root / "watch", root / "output"
                watch.mkdir()
                video = watch / "download.ABC-123.mp4"
                video.write_bytes(b"video contents")
                for name in ("ABC-123.nfo", "poster.jpg", "fanart.jpg"):
                    (watch / name).write_bytes(b"old metadata")
                kwargs = dict(mode=mode, by_month=False, watch_dir=str(watch), min_bytes=0)
                first = library._archive_file(video, str(output), "ABC-123", **kwargs)
                self.assertTrue(first["archived"])
                for name in ("ABC-123.nfo", "poster.jpg", "fanart.jpg"):
                    (watch / name).write_bytes(b"fresh metadata")
                result = library._archive_file(video, str(output), "ABC-123", refresh_sidecars=True, **kwargs)
                self.assertTrue(result["archived"])
                target = Path(result["target_dir"])
                self.assertEqual(len(list(target.glob("*.mp4"))), 1)
                self.assertEqual((target / "ABC-123.nfo").read_bytes(), b"fresh metadata")
                self.assertEqual((target / "poster.jpg").read_bytes(), b"fresh metadata")
                self.assertEqual(video.read_bytes(), b"video contents")

    def test_manual_save_can_defer_monitor_refresh(self):
        with mock.patch.object(main, "load_config", return_value={}), \
                mock.patch.object(main, "save_config", return_value=True), \
                mock.patch.object(library, "ensure_monitor") as ensure:
            asyncio.run(main.api_set_config(main.ConfigUpdateRequest(scrape_enabled=True), refresh_monitor=False))
        ensure.assert_not_called()

    def test_stop_wakes_monitor_without_waiting_for_poll_interval(self):
        async def run():
            config = {"scrape_enabled": True, "scrape_interval": 3600}

            async def scan(_config):
                config["scrape_enabled"] = False
                library.ensure_monitor()
                return 0

            with mock.patch.object(library, "load_config", side_effect=lambda: dict(config)), \
                    mock.patch.object(library, "_monitor_wakeup", asyncio.Event()), \
                    mock.patch.object(library, "_scan_serialized", side_effect=scan), \
                    mock.patch.dict(library._monitor_state):
                await asyncio.wait_for(library._monitor_loop(), timeout=0.5)
                self.assertFalse(library._monitor_state["running"])

        asyncio.run(run())

    def test_http_config_validation_and_hardlink_endpoint(self):
        from fastapi.testclient import TestClient
        with tempfile.TemporaryDirectory() as raw, mock.patch.object(
                config_manager, "CONFIG_PATH", Path(raw) / "settings.json"), \
                mock.patch.object(main.auth, "AUTH_ENABLED", False), \
                mock.patch.object(library, "ensure_monitor"):
            client = TestClient(main.app)
            response = client.post("/api/config", json={"scrape_multi_enabled": True,
                                                       "scrape_directory_pairs": []})
            self.assertEqual(response.status_code, 400)
            self.assertFalse(config_manager.CONFIG_PATH.exists())
            response = client.post("/api/config", json={"scrape_enabled": False})
            self.assertTrue(response.json()["success"])
            response = client.post("/api/library/scrape/test-hardlink", json={
                "watch_dir": raw, "output_dir": raw})
            self.assertTrue(response.json()["supported"])
            response = client.post("/api/library/scrape/run-once?mapping_index=99&force=true")
            self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
