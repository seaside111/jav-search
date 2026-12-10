"""Serve a JavDB preview through the deployment's outgoing connection."""

from dataclasses import dataclass, field
import re
from secrets import token_urlsafe
from threading import Lock
from time import monotonic
from urllib.parse import urljoin, urlsplit

from fastapi.responses import Response, StreamingResponse
import httpx
from anyio import CancelScope


_PREFIX = "/api/javdb/app/preview-media"
_PLAYBACK_TTL = 30 * 60
_MAX_PLAYBACKS = 32
_MAX_RESOURCES = 512
_MAX_PLAYLIST_BYTES = 512 * 1024
_PLAYLIST_TYPE = "application/vnd.apple.mpegurl"
_RESOURCE_HOSTS = {"javdb.com", "ygp.blxr5es.com"}
_HLS_URI = re.compile(r'(\bURI=")([^"\r\n]+)(")')
_RANGE = re.compile(r"bytes=(?:\d{1,15}-\d{0,15}|-\d{1,15})")
_NO_STORE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
_MEDIA_TYPES = {"application/octet-stream", "application/mp4", "video/mp2t", "video/mp4", "video/iso.segment",
                "audio/mp4", "audio/aac", "audio/mpeg", "text/vtt"}


@dataclass(frozen=True)
class Resource:
    url: str = field(repr=False)
    playlist: bool = False


@dataclass
class Playback:
    expires_at: float
    proxy: str | None = field(repr=False)
    resources: dict[str, Resource] = field(default_factory=dict, repr=False)
    paths: dict[Resource, str] = field(default_factory=dict, repr=False)


_playbacks: dict[str, Playback] = {}
_lock = Lock()


def _allowed_resource(url: str) -> bool:
    if len(url) > 4096 or any(ord(char) < 33 or char == "\\" for char in url):
        return False
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
    except ValueError:
        return False
    return parsed.scheme == "https" and parsed.netloc == host and not parsed.fragment and host in _RESOURCE_HOSTS


def start_playback(url: str, proxy: str | None) -> str:
    if not _allowed_resource(url):
        raise ValueError("Invalid JavDB preview origin")
    handle = token_urlsafe(18)
    root = Resource(url, playlist=True)
    now = monotonic()
    playback = Playback(now + _PLAYBACK_TTL, proxy, {"0.m3u8": root}, {root: "0.m3u8"})
    with _lock:
        for key in [key for key, active in _playbacks.items() if active.expires_at <= now]:
            _playbacks.pop(key)
        if len(_playbacks) >= _MAX_PLAYBACKS:
            _playbacks.pop(next(iter(_playbacks)))
        _playbacks[handle] = playback
    return f"{_PREFIX}/{handle}/0.m3u8"


def _resource_path(handle: str, playback: Playback, base: str, href: str, playlist: bool) -> str:
    url = urljoin(base, href)
    if not _allowed_resource(url):
        raise ValueError("Unsupported JavDB preview resource")
    resource = Resource(url, playlist or urlsplit(url).path.lower().endswith(".m3u8"))
    with _lock:
        name = playback.paths.get(resource)
        if name is None:
            if len(playback.resources) >= _MAX_RESOURCES:
                raise ValueError("Too many JavDB preview resources")
            name = str(len(playback.resources)) + (".m3u8" if resource.playlist else "")
            playback.paths[resource] = name
            playback.resources[name] = resource
    return f"{_PREFIX}/{handle}/{name}"


def _rewrite_playlist(handle: str, playback: Playback, base: str, playlist: str) -> str:
    if not playlist.startswith("#EXTM3U"):
        raise ValueError("Invalid JavDB preview playlist")
    lines = []
    variant = False
    for raw_line in playlist.splitlines():
        line = raw_line.strip()
        if not line:
            lines.append("")
        elif line.startswith("#"):
            tag = line.partition(":")[0]
            if tag in ("#EXT-X-CONTENT-STEERING", "#EXT-X-DEFINE"):
                raise ValueError("Unsupported JavDB preview playlist type")
            is_playlist = tag in ("#EXT-X-MEDIA", "#EXT-X-I-FRAME-STREAM-INF", "#EXT-X-RENDITION-REPORT")
            lines.append(_HLS_URI.sub(lambda m: m[1] + _resource_path(handle, playback, base, m[2], is_playlist) + m[3], line))
            if tag == "#EXT-X-STREAM-INF":
                variant = True
        else:
            lines.append(_resource_path(handle, playback, base, line, variant))
            variant = False
    return "\n".join(lines) + "\n"


async def _open_upstream(client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> httpx.Response:
    for _ in range(4):
        response = await client.send(client.build_request("GET", url, headers=headers), stream=True)
        if not response.is_redirect:
            return response
        location = response.headers.get("location", "")
        await response.aclose()
        url = urljoin(url, location)
        if not location or not _allowed_resource(url):
            break
    raise ValueError("Unsupported JavDB preview redirect")


async def serve_resource(handle: str, name: str, range_header: str = "") -> Response:
    with _lock:
        playback = _playbacks.get(handle)
        resource = playback.resources.get(name) if playback and playback.expires_at > monotonic() else None
    if resource is None or playback is None:
        return Response(status_code=404, headers=_NO_STORE)
    headers = {"Accept-Encoding": "identity", "Referer": "https://javdb.com/", "User-Agent": "Dart/3.14 (dart:io)"}
    if range_header and not resource.playlist:
        if not _RANGE.fullmatch(range_header):
            return Response(status_code=416, headers=_NO_STORE)
        headers["Range"] = range_header

    client = None
    response = None
    streaming = False
    try:
        client = httpx.AsyncClient(proxy=playback.proxy, trust_env=False, follow_redirects=False,
                                   timeout=httpx.Timeout(15, connect=6))
        response = await _open_upstream(client, resource.url, headers)
        if response.status_code == 416:
            range_info = response.headers.get("content-range")
            return Response(status_code=416, headers={**_NO_STORE, **({"Content-Range": range_info} if range_info else {})})
        if response.status_code not in (200, 206):
            return Response(status_code=502, headers=_NO_STORE)
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if resource.playlist or content_type in (_PLAYLIST_TYPE, "application/x-mpegurl", "audio/mpegurl", "audio/x-mpegurl"):
            data = bytearray()
            async for chunk in response.aiter_bytes(32768):
                data.extend(chunk)
                if len(data) > _MAX_PLAYLIST_BYTES:
                    return Response(status_code=502, headers=_NO_STORE)
            manifest = _rewrite_playlist(handle, playback, str(response.url), data.decode("utf-8-sig"))
            return Response(manifest, media_type=_PLAYLIST_TYPE, headers=_NO_STORE)
        if content_type and content_type not in _MEDIA_TYPES:
            return Response(status_code=502, headers=_NO_STORE)

        async def stream():
            try:
                async for chunk in response.aiter_raw():
                    yield chunk
            finally:
                with CancelScope(shield=True):
                    await response.aclose()
                    await client.aclose()

        forwarded = {key: response.headers[key] for key in ("content-range", "accept-ranges", "content-length", "content-encoding")
                     if key in response.headers}
        streaming = True
        return StreamingResponse(stream(), status_code=response.status_code,
                                 media_type=content_type or "application/octet-stream", headers={**_NO_STORE, **forwarded})
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        return Response(status_code=502, headers=_NO_STORE)
    finally:
        if not streaming:
            with CancelScope(shield=True):
                if response is not None:
                    await response.aclose()
                if client is not None:
                    await client.aclose()
