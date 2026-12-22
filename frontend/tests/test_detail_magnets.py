"""Run with python frontend/tests/test_detail_magnets.py (Playwright Chromium)."""

import json
from base64 import b64decode
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright


HTML = Path(__file__).resolve().parents[1] / "index.html"
CODE = "TEST-001"
DMM = {"code": CODE, "title": "DMM fixture", "source": "DMM/FANZA",
       "url": "https://video.dmm.co.jp/av/content/?id=test00001",
       "cover": "https://example.test/dmm.jpg",
       "actors": [{"name": "Fixture Actor"}], "tags": ["DMM tag"], "description": "DMM description",
       "detail_loaded": True, "samples": ["https://example.test/sample.jpg"], "magnets": []}
AVSOX_URL = "https://avsox.website/example"
JAVDB = {"code": CODE, "title": "JavDB fixture", "source": "JavDB",
         "cover": "https://example.test/javdb.jpg",
         "url": "https://javdb.com/v/Example1", "detail_loaded": False, "has_magnet": True,
         "sources": ["JavDB", "AVSOX"], "source_urls": {"AVSOX": AVSOX_URL}}
MAGNETS = [{"name": "Ordinary fixture", "link": "magnet:?xt=urn:btih:" + "a" * 40},
           {"name": "LTX fixture", "link": "magnet:?xt=urn:btih:" + "b" * 40, "is_ltx": True}]
PIXEL = b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")


@contextmanager
def fixture():
    release_javdb = Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def send(self, data, content_type="application/json"):
            body = data if isinstance(data, bytes) else json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                pass  # Reload or close can cancel lazy cover downloads.

        def do_GET(self):
            uri = urlsplit(self.path)
            if uri.path == "/":
                self.send(HTML.read_bytes(), "text/html; charset=utf-8")
            elif uri.path == "/api/config":
                self.send({"show_latest": True, "sources": ["javdb", "dmm"],
                           "latest_sources": ["javdb", "dmm"], "javdb_app_enabled": False,
                           "javdb_flaresolverr_url": "http://example.test:8191"})
            elif uri.path == "/api/latest":
                source = parse_qs(uri.query)["source"][0]
                if source == "javdb":
                    release_javdb.wait(10)
                self.send({"success": True, "results": [JAVDB if source == "javdb" else DMM]})
            elif uri.path == "/api/img":
                self.send(PIXEL, "image/gif")
            else:
                self.send({"success": True})

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            detail = {**JAVDB, "detail_loaded": True, "magnets": MAGNETS,
                      "tags": ["JavDB tag"], "samples": ["https://example.test/javdb-sample.jpg"],
                      "actors": [{"name": "Fixture Actor", "avatar": "https://example.test/actor.jpg"}]}
            if self.path == "/api/details":
                self.send({"success": True, "results": [detail if item["url"] == JAVDB["url"] else DMM
                                                        for item in req["items"]]})
            elif self.path == "/api/details/resolve" and req.get("source") == "javdb":
                self.send({"success": True, "status": "ok", "detail": detail, "url": JAVDB["url"]})
            elif self.path == "/api/details/resolve" and req.get("source") == "avsox" and req.get("url") == AVSOX_URL:
                self.send({"success": True, "status": "ok", "detail": {"tags": ["AVSOX tag"]}, "url": AVSOX_URL})
            else:
                self.send({"success": True, "status": "disabled", "detail": None})

    # Windows can allocate low ephemeral ports (including SIP 5060/5061),
    # which browsers reject before any fixture request reaches the server.
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    while server.server_port in {5060, 5061, 554, 6000, *range(6665, 6670), 6697, 10080}:
        server.server_close()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    with server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/", release_javdb
        finally:
            release_javdb.set()
            server.shutdown()
            thread.join()


def run(browser, open_before_javdb):
    with fixture() as (base, release_javdb):
        page = browser.new_page()
        try:
            page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base) else route.abort())
            page.goto(base)
            card = page.locator(".card").filter(has_text=CODE)
            expect(card.locator(".card-title")).to_have_text(DMM["title"])
            if open_before_javdb:
                card.locator(".card-cover").click()
                expect(page.locator("#detailOverlay")).to_have_class("detail-overlay open")
            release_javdb.set()
            expect(card.locator(".card-title")).to_have_text(JAVDB["title"])
            if not open_before_javdb:
                card.locator(".card-cover").click()
            links = page.locator("#detailContent .detail-magnet a.mag-link")
            expect(links).to_have_count(2, timeout=4000)
            assert [link.get_attribute("href") for link in links.all()] == [row["link"] for row in MAGNETS]
            expect(page.locator("#detailContent .detail-sample img")).to_have_count(2)
            expect(page.locator("#detailContent .detail-sample img").first).to_be_visible()
            expect(page.locator("#detail-desc")).to_have_text(DMM["description"])
            actor = page.locator("#detailContent .detail-actor").filter(has_text="Fixture Actor")
            expect(actor).to_have_count(1)
            expect(actor.locator("img")).to_be_visible()
            for tag in ("DMM tag", "JavDB tag", "AVSOX tag"):
                expect(page.locator("#detailContent .detail-tag").filter(has_text=tag)).to_be_visible()
            if not open_before_javdb:
                verify_supplemental_links(page)
        finally:
            page.close()


def verify_supplemental_links(page):
    primary = {"name": "Primary magnet", "link": MAGNETS[1]["link"] + "&tr=https://example.test/announce"}
    result = page.evaluate("""({dmm, javdb, primary, supplemental}) => {
        const card = {...dmm, source_urls: {JavDB: javdb.url}, magnets: [primary]};
        const sources = detailExtraSources(card);
        mergeExtraDetail(card, {magnets: supplemental}, 'javdb', javdb.url);
        return {sources, magnets: card.magnets};
    }""", {"dmm": DMM, "javdb": JAVDB, "primary": primary, "supplemental": MAGNETS})
    assert "javdb" in result["sources"]
    assert result["magnets"] == [{**primary, "is_ltx": True}, MAGNETS[0]]


def verify_fc2_limit(browser):
    config = {"show_latest": True, "sources": ["fc2"], "latest_sources": ["fc2"],
              "latest_limits": {"fc2": 60}, "fc2_latest_caps": {"legacy": 100, "app": 20},
              "javdb_app_enabled": False}
    with fixture() as (base, _release):
        page = browser.new_page()
        try:
            def handle(route):
                request = route.request
                path = urlsplit(request.url).path
                if not request.url.startswith(base):
                    route.abort()
                elif path == "/api/config":
                    if request.method == "POST":
                        config.update(request.post_data_json)
                        route.fulfill(json={"success": True})
                    else:
                        route.fulfill(json=config)
                elif path == "/api/latest":
                    if config["javdb_app_enabled"]:
                        assert parse_qs(urlsplit(request.url).query) == {"source": ["fc2"], "zone": ["fc2"], "page": ["1"]}
                        route.fulfill(json={"success": False, "results": [], "app": "session_expired"})
                        return
                    requested = config["latest_limits"]["fc2"]
                    returned = min(100, requested)
                    results = [{"code": f"FC2-PPV-{5000000 + i}", "source": "FC2", "detail_loaded": True}
                               for i in range(returned)]
                    route.fulfill(json={"success": True, "results": results, "fc2_latest": {
                        "app": "disabled",
                        "requested": requested, "returned": returned,
                    }})
                else:
                    route.continue_()

            page.route("**/*", handle)
            page.goto(base)
            page.locator('button[onclick="openSettings()"]').click()
            limit = page.locator("#cfgLatestFc2")
            prefer_app = page.locator("#cfgJavdbAppEnabled")
            sort = page.locator("#cfgJavdbAppLatestSort")
            expect(sort).to_be_disabled()
            expect(sort).to_have_value("update")
            expect(limit).to_have_value("60")
            expect(limit).to_have_attribute("max", "100")
            prefer_app.check()
            expect(sort).to_be_enabled()
            expect(limit).to_be_disabled()
            expect(limit).to_have_value("60")
            expect(page.locator("#cfgLatestJavdbMixed")).to_be_disabled()
            with page.expect_response(lambda r: "/api/latest?source=fc2" in r.url):
                page.locator('button[onclick="saveSettings()"]').click()
            assert config["latest_limits"]["fc2"] == 60
            expect(page.locator("#statusText")).to_contain_text("JavDB App 会话已失效")
            prefer_app.uncheck()
            limit.fill("100")
            expect(limit).to_have_attribute("max", "100")
            with page.expect_response(lambda r: "/api/latest?source=fc2" in r.url):
                page.locator('button[onclick="saveSettings()"]').click()
            assert config["latest_limits"]["fc2"] == 100
        finally:
            page.close()


def verify_home_sort(browser):
    config = {"show_latest": True, "sources": ["javdb"], "javdb_app_enabled": True,
              "javdb_app_session_saved": True, "fc2_latest_use_sukebei": False}
    zones = ["uncensored", "censored", "fc2"]
    calls = []
    with fixture() as (base, _):
        page = browser.new_page()

        def handle(route):
            request = route.request
            uri = urlsplit(request.url)
            if not request.url.startswith(base):
                route.abort()
            elif uri.path == "/api/config":
                if request.method == "POST":
                    config.update(request.post_data_json)
                    route.fulfill(json={"success": True})
                else:
                    route.fulfill(json=config)
            elif uri.path == "/api/latest":
                params = parse_qs(uri.query)
                zone, number = params["zone"][0], int(params["page"][0])
                order = config.get("javdb_app_latest_sort", "update")
                calls.append((order, zone, number))
                row = {"source": "JavDB", "code": f"{order}-{zone}", "title": "Fixture"}
                route.fulfill(json={"success": True, "results": [row], "has_more": False,
                                    "zone": zone, "page": number, "app": "ready"})
            else:
                route.continue_()

        try:
            page.route("**/*", handle)
            page.goto(base)
            cards = page.locator(".card-code")
            expect(cards).to_have_text([f"update-{z}" for z in zones])
            settings = page.locator('button[onclick="openSettings()"]')
            settings.click()
            sort = page.locator("#cfgJavdbAppLatestSort")
            expect(sort).to_have_value("update")
            sort.select_option("release")
            page.locator('button[onclick="saveSettings()"]').click()
            expect(cards).to_have_text([f"release-{z}" for z in zones])
            assert config["javdb_app_latest_sort"] == "release"
            page.reload()
            expect(page.locator("#statusText")).to_contain_text("缓存")
            expect(cards).to_have_text([f"release-{z}" for z in zones])
            settings.click()
            expect(sort).to_have_value("release")
            # A changed setting from another client invalidates the saved list.
            config["javdb_app_latest_sort"] = "update"
            page.reload()
            expect(cards).to_have_text([f"update-{z}" for z in zones])
            assert calls == [(order, z, 1) for order in ("update", "release", "update") for z in zones]
        finally:
            page.close()


def verify_search_sources(browser):
    config = {"show_latest": False, "sources": ["javdb", "fc2", "dmm"],
              "javdb_app_enabled": True, "javdb_app_session_saved": True}
    with fixture() as (base, _):
        page = browser.new_page()
        requests, errors = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def handle(route):
            request = route.request
            path = urlsplit(request.url).path
            if not request.url.startswith(base):
                route.abort()
            elif path == "/api/config":
                route.fulfill(json=config)
            elif path == "/api/search":
                body = request.post_data_json
                requests.append(body)
                row = {**JAVDB, "javdb_web": body["search_source"] == "javdb_web"}
                route.fulfill(json={"success": True, "mode": body["mode"], "total": 1, "results": [row]})
            elif path == "/api/details":
                requests.append(request.post_data_json)
                route.fulfill(json={"success": True, "results": [{**JAVDB, "detail_loaded": True}]})
            elif path.startswith(("/api/details/", "/api/javdb/app/")):
                errors.append(path)
                route.abort()
            else:
                route.continue_()

        try:
            page.route("**/*", handle)
            page.goto(base)
            source = page.locator("#sourceSelect")
            mode = page.locator("#modeSelect")
            expect(source.locator("option")).to_have_text(["全部来源", "JavDB 网页", "JavDB API", "FC2", "DMM/FANZA"])
            expect(source).to_have_value("all")
            source.select_option("javdb_web")
            mode.select_option("code")
            page.reload()
            expect(source).to_have_value("javdb_web")
            expect(mode).to_have_value("code")
            page.locator("#searchInput").fill(CODE)
            page.locator("#searchBtn").click()
            expect(page.locator(".card-code")).to_have_text(CODE)
            assert requests == [{"query": CODE, "mode": "code", "search_source": "javdb_web"}]
            source.select_option("javdb_api")
            page.evaluate("openDetail(0)")
            assert requests[-1]["javdb_web"] is True
            expect(page.locator("#detailContent")).not_to_contain_text("检查预告片")
            page.evaluate("closeDetail()")
            with page.expect_response("**/api/search"):
                page.locator("#searchBtn").click()
            assert requests[-1]["search_source"] == "javdb_api"
            page.reload()
            expect(source).to_have_value("javdb_api")
            for width in (320, 390, 740, 768, 1024):
                page.set_viewport_size({"width": width, "height": 720})
                expect(source).to_be_visible()
                expect(mode).to_be_visible()
                assert page.locator("header").evaluate("el => el.scrollWidth <= el.clientWidth")
                assert page.locator("#searchInput").bounding_box()["width"] >= 100
            config["javdb_app_enabled"] = False
            page.reload()
            expect(source.locator("option")).to_have_count(4)
            expect(source).to_have_value("all")
            assert not errors, errors
        finally:
            page.close()


def verify_fc2_number_order(browser, seeds_enabled):
    config = {"show_latest": True, "sources": ["fc2"], "fc2_latest_use_sukebei": seeds_enabled,
              "javdb_app_enabled": True, "javdb_app_session_saved": True}
    first = [5002405, 5002603, *range(5002410, 5002428)]
    second = [5002301, 5002613, 5002405, *range(5002302, 5002319)]
    third = [5002701, 5002202, 5002301, 5002406]
    seeds = [5002603, 5002609, 999999, *range(5002406, 5002410), *range(5002180, 5002202)] if seeds_enabled else []
    with fixture() as (base, _):
        page = browser.new_page()
        calls, errors = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def handle(route):
            request = route.request
            uri = urlsplit(request.url)
            if not request.url.startswith(base):
                route.abort()
            elif uri.path == "/api/config":
                route.fulfill(json=config)
            elif uri.path == "/api/latest/fc2-seeds":
                calls.append("seeds")
                route.fulfill(json={"success": True, "results": [
                    {"code": f"FC2-{n}", "source": "FC2", "title": "Seed", "fc2_seed": True,
                     "url": f"https://fc2ppvdb.com/articles/{n}"} for n in seeds]})
            elif uri.path == "/api/latest":
                params = parse_qs(uri.query)
                number = int(params["page"][0])
                calls.append(number)
                metadata = {}
                if "5002408" in params.get("seed_numbers", [""])[0].split(","):
                    metadata["5002408"] = {"title": "Warmed MissAV title"}
                rows = [{"code": f"FC2-PPV-{n}", "source": "JavDB", "title": "App",
                         "url": f"https://javdb.com/v/Test{n}"} for n in {1: first, 2: second, 3: third}.get(number, [])]
                route.fulfill(json={"success": True, "zone": "fc2", "app": "ready", "page": number,
                                    "has_more": number < 3, "results": rows, "seed_metadata": metadata})
            elif uri.path == "/api/details" and request.post_data_json["items"][0]["source"] == "FC2":
                seed = request.post_data_json["items"][0]
                route.fulfill(json={"success": True, "results": [{**seed, "title": "MissAV", "detail_loaded": True}]})
            elif uri.path.startswith(("/api/details", "/api/javdb/app")):
                errors.append(uri.path)
                route.abort()
            else:
                route.continue_()

        def visible():
            return [int(code.split("-")[-1]) for code in page.locator(".card-code").all_text_contents()]

        try:
            page.route("**/*", handle)
            page.goto(base)
            page.locator("#sourceFilter button", has_text="JavDB FC2").click()
            initial = sorted(set(first + seeds), reverse=True)
            assert visible() == initial[:20]
            assert page.evaluate("currentResults.find(r => r.code.endsWith('2603')).title") == "App"
            next_btn = page.locator("#pagination button", has_text="下一页")
            if seeds_enabled:
                page.evaluate("openDetail(pageIndices(1)[0])")
                expect(page.locator("#detailContent")).to_contain_text("MissAV")
                page.evaluate("closeDetail()")
            assert sorted(calls, key=str) == ([1, "seeds"] if seeds_enabled else [1])
            with page.expect_response("**/api/latest?source=fc2&zone=fc2&page=2*"):
                page.evaluate("gotoPage(currentPage+1); gotoPage(currentPage+1)")
            pool = sorted((set(initial) | set(second)) - set(initial[:20]), reverse=True)
            expect(page.locator(".card-code").first).to_have_text("FC2-PPV-5002613")
            assert visible() == pool[:20]
            if seeds_enabled:
                assert page.evaluate("currentResults.find(r => r.code.endsWith('2408')).title") == "Warmed MissAV title"
            page.reload()
            expect(page.locator("#statusText")).to_contain_text("缓存")
            assert visible() == pool[:20]
            page.evaluate("gotoPage(1)")
            assert visible() == initial[:20]
            next_btn.click()
            assert visible() == pool[:20]
            with page.expect_response("**/api/latest?source=fc2&zone=fc2&page=3*"):
                next_btn.click()
            last = sorted((set(pool) | set(third)) - set(pool[:20]) - set(initial[:20]), reverse=True)
            expect(page.locator(".card-code").first).to_have_text("FC2-PPV-5002701")
            assert visible() == last[:20]
            if seeds_enabled:
                assert 5002301 in last[:20]  # Deferred from App page two.
                next_btn.click()
                assert visible() == last[20:]  # No fourth API page after a short response.
            expect(page.locator("#pagination button", has_text="已到末页")).to_be_disabled()
            page.evaluate("gotoPage(2)")
            assert visible() == pool[:20]
            page.evaluate("gotoPage(1)")
            assert visible() == initial[:20]
            assert sorted(calls, key=str) == ([1, 2, 3, "seeds"] if seeds_enabled else [1, 2, 3])
            if seeds_enabled:
                # A failed page must not spend the carryover. Only a deliberate retry
                # can repeat the request, and a paused session can still read local rows.
                page.evaluate("loadLatest()")
                page.locator("#sourceFilter button", has_text="JavDB FC2").click()
                calls.clear()

                def fail_page(route):
                    index = int(parse_qs(urlsplit(route.request.url).query)["page"][0])
                    calls.append(index)
                    status = "unavailable" if len(calls) == 1 else "access_restricted"
                    route.fulfill(json={"success": False, "zone": "fc2", "app": status,
                                        "page": index, "results": []})

                page.route("**/api/latest?source=fc2&zone=fc2&page=*", fail_page)
                next_btn.click()
                retry = page.locator("#pagination button", has_text="重试下一页")
                expect(retry).to_be_enabled()
                assert calls == [2] and visible() == initial[:20]
                retry.click()
                expect(page.locator("#pagination .pg-info")).to_contain_text("第 2 页")
                assert visible() == initial[20:40]
                next_btn.click()
                expect(page.locator("#pagination button", has_text="已暂停")).to_be_disabled()
                assert visible() == initial[40:] and calls == [2, 2]
            assert not errors, errors
        finally:
            page.close()


def verify_zone_paging(browser):
    config = {"show_latest": True, "sources": ["javdb", "javbus", "fc2"],
              "javdb_latest_mixed": True, "javdb_app_enabled": True, "javdb_app_session_saved": True}
    zones = ["uncensored", "censored", "fc2"]
    labels = ["JavDB 无码", "JavDB 有码", "JavDB FC2"]
    with fixture() as (base, _):
        page = browser.new_page()
        calls, held, errors = [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def handle(route):
            uri = urlsplit(route.request.url)
            if not route.request.url.startswith(base):
                route.abort()
            elif uri.path == "/api/config":
                route.fulfill(json=config)
            elif uri.path == "/api/latest":
                params = parse_qs(uri.query)
                if params["source"] == ["javbus"]:
                    route.fulfill(json={"success": True, "results": [
                        {"code": "censored-115", "source": "JavBus", "title": "merged"}]})
                    return
                assert params["source"] == ["javdb"]
                zone, number = params["zone"][0], int(params["page"][0])
                calls.append((zone, number))
                movies = [{"source": "JavDB", "javdb_zone": zone, "title": "Example",
                           "sources": ["FC2", "JavDB"] if zone == "fc2" else ["JavDB"],
                           "code": f"{zone}-{number}{i:02d}"} for i in range(20)]
                reply = {"success": True, "app": "ready", "zone": zone, "page": number,
                         "results": movies, "has_more": True}
                if zone == "uncensored" or (zone == "censored" and number == 2):
                    held.append((route, reply))
                elif number == 2:
                    route.fulfill(json={**reply, "results": movies[:3], "has_more": False})
                else:
                    route.fulfill(json=reply)
            elif uri.path.startswith(("/api/details", "/api/javdb/app")):
                errors.append(uri.path)
                route.abort()
            else:
                route.continue_()

        def pending_response():
            # The request event can precede the route callback. Pump Playwright until intercepted.
            for _ in range(100):
                if held:
                    return held.pop()
                page.wait_for_timeout(20)
            raise AssertionError(f"Missing intercepted list request: {calls}")

        def select(label):
            page.locator("#sourceFilter button", has_text=label).click()

        try:
            page.route("**/*", handle)
            with page.expect_request("**/api/latest?source=javdb&zone=uncensored&page=1"):
                page.goto(base)
            expect(page.locator(".card-code").first).to_have_text("censored-115")
            assert calls == [(zones[0], 1)]
            route, reply = pending_response()
            route.fulfill(json=reply)
            tabs = page.locator("#sourceFilter button")
            expect(tabs).to_have_count(5)
            assert tabs.all_text_contents()[2:] == [f"{label} 20" for label in labels]
            expected = [(zone, 1) for zone in zones]
            assert calls == expected
            page.locator("#pagination button", has_text="下一页").click()
            for label, zone in zip(labels, zones):
                select(label)
                assert page.locator(".card-code").all_text_contents() == [f"{zone}-1{i:02d}" for i in range(20)]
            assert calls == expected
            select(labels[1])
            with page.expect_request("**/api/latest?source=javdb&zone=censored&page=2"):
                page.evaluate("gotoPage(2); gotoPage(2)")
            select(labels[2])
            route, reply = pending_response()
            route.fulfill(json=reply)
            expect(tabs.nth(3)).to_contain_text("40")
            expect(page.locator(".card-code").first).to_have_text("fc2-100")
            select(labels[1])
            next_btn = page.locator("#pagination button", has_text="下一页")
            next_btn.click()
            expect(page.locator(".card-code").first).to_have_text("censored-200")
            page.locator("#pagination button", has_text="上一页").click()
            next_btn.click()
            select(labels[2])
            next_btn.click()
            expect(page.locator(".card")).to_have_count(3)
            expect(page.locator("#pagination button", has_text="已到末页")).to_be_disabled()
            select(labels[1])
            page.reload()
            expect(page.locator(".card-code").first).to_have_text("censored-200")
            assert calls == expected + [("censored", 2), ("fc2", 2)]
            assert not errors, errors
            with page.expect_request("**/api/latest?source=javdb&zone=uncensored&page=1"):
                page.evaluate("void loadLatest()")
            route, reply = pending_response()
            route.fulfill(json={**reply, "success": False, "results": [], "app": "access_restricted"})
            expect(page.locator("#statusText")).to_contain_text("已暂停")
            assert calls[5:] == [("uncensored", 1)]
        finally:
            page.close()


def verify_app_browsing(browser, supplemental=False):
    config = {"show_latest": True, "sources": ["javdb", "javbus"], "latest_sources": ["javdb"],
              "javdb_app_enabled": True, "javdb_prefetch_extras": True, "javdb_app_session_saved": True}
    movies = [{**JAVDB, "source_urls": {}, "sources": ["JavDB"], "code": f"TEST-{i:03d}",
               "url": f"https://javdb.com/v/Example{i}"} for i in range(1, 21)]
    movies[-1]["cover"] = ""
    if supplemental:
        movies[0] = {**movies[0], "source": "JavBus", "url": "https://example.test/one",
                     "source_urls": {"JavDB": JAVDB["url"]}, "detail_loaded": True}
    with fixture() as (base, _):
        page = browser.new_page()
        calls, held, errors = [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            def handle(route):
                request = route.request
                path = urlsplit(request.url).path
                if not request.url.startswith(base):
                    route.abort()
                elif path == "/api/config":
                    route.fulfill(json=config)
                elif path == "/api/latest":
                    zone = parse_qs(urlsplit(request.url).query)["zone"][0]
                    route.fulfill(json={"success": True, "zone": zone, "page": 1, "app": "ready",
                                        "results": movies if zone == "uncensored" else []})
                elif path.startswith("/api/details"):
                    calls.append(path)
                    body = request.post_data_json
                    assert body.get("opened") is True
                    item = body.get("items", [body])[0]
                    assert len(body.get("items", [body])) == 1
                    detail = {**item, "javdb_magnets_pending": True, "detail_loaded": True,
                              "description": "detail received"}
                    reply = {"success": True, "results": [detail], "detail": detail, "url": item["url"]}
                    if item["url"].endswith("Example2"):
                        held.append((route, reply))
                    else:
                        route.fulfill(json=reply)
                elif path.startswith("/api/javdb/app/"):
                    calls.append(path)
                    route.fulfill(json={"status": "ok", "magnets": MAGNETS})
                else:
                    route.continue_()

            page.route("**/*", handle)
            page.goto(base)
            expect(page.locator(".card").first).to_be_visible()
            page.evaluate("showPage(2)")
            page.evaluate("showPage(1)")
            page.reload()
            page.wait_for_load_state("networkidle")
            assert calls == [], calls
            page.locator(".card .card-cover").first.click()
            expect(page.locator("#detailContent .detail-magnet a.mag-link")).to_have_count(2)
            page.evaluate("closeDetail()")
            page.evaluate("openDetail(0)")
            expect(page.locator("#detailContent .detail-magnet a.mag-link")).to_have_count(2)
            page.evaluate("closeDetail()")
            expected = ["/api/details/resolve" if supplemental else "/api/details", "/api/javdb/app/magnets/Example1"]
            assert calls == expected, calls
            with page.expect_request("**/api/details"):
                page.locator(".card .card-cover").nth(1).click()
            page.wait_for_function("() => document.getElementById('detailOverlay').classList.contains('open')")
            assert held, calls
            page.evaluate("closeDetail()")
            route, reply = held.pop()
            route.fulfill(json=reply)
            page.wait_for_load_state("networkidle")
            assert calls == expected + ["/api/details"], calls
            page.evaluate("openDetail(1)")
            expect(page.locator("#detailContent .detail-magnet a.mag-link")).to_have_count(2)
            assert calls == expected + ["/api/details", "/api/javdb/app/magnets/Example2"], calls
            assert not errors, errors
        finally:
            page.close()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            verify_home_sort(browser)
            print("PASS default update order, release preference, refresh and cache isolation")
            verify_search_sources(browser)
            print("PASS enabled search sources, channel persistence, detail routing and responsive layout")
            for seeds_enabled in (False, True):
                verify_fc2_number_order(browser, seeds_enabled)
                print(f"PASS FC2 mixed paging, carryover, stable earlier pages and request count, seeds={seeds_enabled}")
            for open_before_javdb in (False, True):
                run(browser, open_before_javdb)
                print(f"PASS DMM first, open before JavDB: {open_before_javdb}")
            verify_zone_paging(browser)
            print("PASS sequential zone lists, manual pagination, merge order, cache and restriction")
            for supplemental in (False, True):
                verify_app_browsing(browser, supplemental)
                print(f"PASS App list, paging, reload, open, magnets, reopen and early close, supplemental={supplemental}")
            verify_fc2_limit(browser)
            print("PASS FC2 limit, save, refresh and expired-session notice")
        finally:
            browser.close()
