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
            self.wfile.write(body)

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

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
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
              "latest_limits": {"fc2": 60}, "fc2_latest_caps": {"legacy": 100, "app": 200},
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
                    requested = config["latest_limits"]["fc2"]
                    returned = min(100, requested)
                    results = [{"code": f"FC2-PPV-{5000000 + i}", "source": "FC2", "detail_loaded": True}
                               for i in range(returned)]
                    route.fulfill(json={"success": True, "results": results, "fc2_latest": {
                        "app": "session_expired" if config["javdb_app_enabled"] else "disabled",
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
            expect(limit).to_have_attribute("max", "200")
            limit.fill("180")
            with page.expect_response(lambda r: "/api/latest?source=fc2" in r.url):
                page.locator('button[onclick="saveSettings()"]').click()
            assert config["latest_limits"]["fc2"] == 180
            expect(page.locator("#statusText")).to_contain_text("FC2 已获取 100/180 条")
            prefer_app.uncheck()
            expect(limit).to_have_attribute("max", "100")
            with page.expect_response(lambda r: "/api/latest?source=fc2" in r.url):
                page.locator('button[onclick="saveSettings()"]').click()
            assert config["latest_limits"]["fc2"] == 100
        finally:
            page.close()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            for open_before_javdb in (False, True):
                run(browser, open_before_javdb)
                print(f"PASS DMM first, open before JavDB: {open_before_javdb}")
            verify_fc2_limit(browser)
            print("PASS FC2 limit, save, refresh and expired-session notice")
        finally:
            browser.close()
