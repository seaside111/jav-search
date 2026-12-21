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
            expect(limit).to_have_value("60")
            expect(limit).to_have_attribute("max", "100")
            prefer_app.check()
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
