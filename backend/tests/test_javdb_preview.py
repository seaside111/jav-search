import re
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

import javdb_preview
import main


ORIGIN = "https://javdb.com/api/v1/movies/ttm3u8/preview/123/0/720p.m3u8?sign=fixture&t=1"
CDN = "https://ygp.blxr5es.com"
PROXY = "http://proxy.example.test:8080"


class Bytes(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data

    async def __aiter__(self):
        yield self.data


class JavdbPreviewTests(unittest.TestCase):
    def test_playback_routes_playlist_key_and_range_through_project_proxy(self):
        requests = []
        clients = []

        async def upstream(request):
            requests.append(request)
            if str(request.url) == ORIGIN:
                return httpx.Response(200, content=f'''#EXTM3U
#EXT-X-KEY:METHOD=AES-128,URI="{CDN}/preview.key?sign=key-fixture"
#EXTINF:3.0,
{CDN}/preview.ts?sign=segment-fixture
#EXT-X-ENDLIST
''')
            if request.url.path == "/preview.key":
                return httpx.Response(200, headers={"Content-Type": "application/octet-stream"}, stream=Bytes(b"fixture key data"))
            return httpx.Response(206, headers={"Content-Type": "video/mp2t", "Content-Range": "bytes 0-2/50"}, stream=Bytes(b"abc"))

        real_client = httpx.AsyncClient

        def mock_client(*, proxy, trust_env, **options):
            clients.append((proxy, trust_env))
            return real_client(transport=httpx.MockTransport(upstream), **options)

        with (patch.object(main.javdb_scraper, "app_enabled", return_value=True),
              patch.object(main, "check_preview", return_value={"status": "available", "url": ORIGIN}),
              patch.object(main, "load_config", return_value={"proxy": PROXY}),
              patch.object(javdb_preview.httpx, "AsyncClient", side_effect=mock_client)):
            client = TestClient(main.app)
            launch = client.get("/api/javdb/app/preview/Test1")
            self.assertEqual(launch.status_code, 200)
            self.assertNotIn("sign=", launch.text)
            manifest = client.get(launch.json()["url"])
            self.assertEqual(manifest.status_code, 200)
            self.assertNotIn(CDN, manifest.text)
            self.assertNotIn("sign=", manifest.text)
            key_path = re.search(r'URI="([^"]+)"', manifest.text)[1]
            segment_path = next(line for line in manifest.text.splitlines() if line.startswith("/api/"))
            self.assertEqual(client.get(key_path).content, b"fixture key data")
            segment = client.get(segment_path, headers={"Range": "bytes=0-2"})
            self.assertEqual((segment.status_code, segment.content), (206, b"abc"))
            self.assertEqual(segment.headers["Content-Range"], "bytes 0-2/50")
            self.assertEqual(client.get(segment_path + "999").status_code, 404)

        self.assertEqual(clients, [(PROXY, False)] * 3)
        self.assertEqual(requests[-1].headers["Range"], "bytes=0-2")
        self.assertNotIn("Authorization", requests[-1].headers)

    def test_playlist_and_redirect_reject_unrelated_hosts(self):
        playback = javdb_preview.Playback(1, None)
        with self.assertRaises(ValueError):
            javdb_preview._rewrite_playlist("fixture", playback, ORIGIN, "#EXTM3U\nhttps://127.0.0.1/private.ts")

        async def upstream(request):
            return httpx.Response(302, headers={"Location": "http://192.0.2.2/private"})

        real_client = httpx.AsyncClient
        client = TestClient(main.app)
        path = javdb_preview.start_playback(ORIGIN, None)
        with patch.object(javdb_preview.httpx, "AsyncClient", side_effect=lambda **kwargs: real_client(transport=httpx.MockTransport(upstream), **kwargs)):
            self.assertEqual(client.get(path).status_code, 502)
