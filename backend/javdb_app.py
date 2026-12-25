"""Own JavDB App API authentication and requests for JAV Search."""

from collections import OrderedDict
from dataclasses import asdict, dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

import config_manager

LATEST_APP_TIMEOUT = 5.0
APP_PAGE_SIZE = 20
SEARCH_PAGE_SIZE = 60
UPGRADE_RETRY_SECONDS = 300
_upgrade_until = 0.0
_request_lock = Lock()
# Windows cannot replace the session file while another thread is reading it.
# Keep file operations separate from the potentially long-running network lock.
_session_file_lock = Lock()
# Single backend process. Only short-lived responses, never passwords or login tokens.
_responses = OrderedDict()
_CACHE_TTL = {"browse": 1200, "search": 1200, "detail": 60, "magnets": 1200}
_blocked = {}


@dataclass(frozen=True)
class LoginChallenge:
    key: str = field(repr=False)
    device_id: str
    expires_at: float


_challenges: dict[str, LoginChallenge] = {}
_challenges_lock = Lock()


@dataclass(frozen=True)
class Session:
    host: str
    device_id: str
    token: str = field(repr=False)
    username: str = field(default="", repr=False)
    paused: str = ""

    @property
    def cache_key(self) -> str:
        return hashlib.sha256(self.token.encode()).hexdigest()[:16]


def _session_path() -> Path:
    return config_manager.CONFIG_PATH.with_name("javdb-app-session.json")


def _valid_session(host, device_id, token, username="") -> Session | None:
    if not all(isinstance(value, str) and value for value in (host, device_id, token)):
        return None
    try:
        url = urlsplit(host)
    except ValueError:
        return None
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        return None
    return Session(host, device_id, token, username if isinstance(username, str) else "")


def load_session() -> Session | None:
    try:
        with _session_file_lock:
            raw = _session_path().read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            session = _valid_session(data.get("host"), data.get("device_id"), data.get("token"), data.get("username"))
            if session and data.get("paused") in ("access_restricted", "auth_required"):
                return replace(session, paused=data["paused"])
            return session
    except (OSError, ValueError):
        pass
    return None


def _save_session(session: Session) -> None:
    path = _session_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".javdb-app-", delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            json.dump({k: v for k, v in asdict(session).items() if k != "paused" or v}, handle)
        with _session_file_lock:
            os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def clear_session() -> dict:
    try:
        with _request_lock, _session_file_lock:
            _session_path().unlink(missing_ok=True)
            _responses.clear()
            _blocked.clear()
    except OSError:
        return {"status": "session_save_failed", "logged_in": bool(load_session())}
    return {"status": "login_required", "logged_in": False}


def _client_path() -> Path:
    suffix = ".exe" if os.name == "nt" else ""
    return Path(__file__).with_name("javdb-app-client" + suffix)


def _request(operation: str, session: Session | None = None, *, timeout: float = 6, **fields) -> dict:
    global _upgrade_until
    # Serialize the actual calls, including misses from concurrent tabs. Recheck
    # the session inside the lock so queued work stops after a refusal or logout.
    if not _request_lock.acquire(timeout=timeout):
        return {"status": "request_timeout"}
    try:
        now = monotonic()
        if session:
            current = load_session()
            if not current or current.cache_key != session.cache_key:
                return {"status": "auth_required"}
            paused = current.paused or _blocked.get(session.cache_key)
            if paused:
                return {"status": paused}
        if operation in ("captcha", "login") and app_status() == "access_restricted":
            return {"status": "access_restricted"}
        if operation in _CACHE_TTL:
            if now < _upgrade_until:
                return {"status": "upgrade_required"}
            key = (session.cache_key, operation, tuple(sorted(fields.items())))
            cached = _responses.get(key)
            if cached and now < cached[0]:
                return cached[1]
        result = _run_client(operation, session, timeout=timeout, **fields)
        status = result.get("status")
        if status == "upgrade_required":
            _upgrade_until = monotonic() + UPGRADE_RETRY_SECONDS
        elif status in ("access_restricted", "auth_required"):
            session = session or load_session()
            if not session:
                return result
            _blocked[session.cache_key] = status
            try:
                _save_session(replace(session, paused=status))
            except OSError:
                print("[JavDB] 无法保存暂停状态，本进程将继续暂停该会话。")
        elif operation in ("check", "login", "probe") and status in ("ok", "route_ok"):
            _upgrade_until = 0.0
        elif operation in _CACHE_TTL:
            ttl = _CACHE_TTL[operation] if status == "ok" else 60
            _responses[key] = (monotonic() + ttl, result)
            if len(_responses) > 128:
                _responses.popitem(last=False)
        return result
    finally:
        _request_lock.release()


def app_status() -> str:
    session = load_session()
    if not session:
        return "login_required"
    paused = session.paused or _blocked.get(session.cache_key)
    if paused:
        return "session_expired" if paused == "auth_required" else paused
    return "upgrade_required" if monotonic() < _upgrade_until else ""


def _run_client(operation: str, session: Session | None, *, timeout: float, **fields) -> dict:
    executable = _client_path()
    device_path = _session_path().with_name("javdb-app-device.json")
    payload = {
        **({"host": session.host, "device_id": session.device_id, "token": session.token} if session else {}),
        **fields,
        "operation": operation,
        "device_path": str(device_path),
        "proxy": config_manager.load().get("proxy") or "",
    }
    try:
        payload["timeout_ms"] = max(1, round(timeout * 1000))
        result = subprocess.run(
            [str(executable)], input=json.dumps(payload).encode(), stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=timeout + 0.25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
        )
        if not result.returncode:
            data = json.loads(result.stdout)
            if isinstance(data, dict):
                return data
    except FileNotFoundError:
        return {"status": "client_unavailable"}
    except subprocess.TimeoutExpired:
        return {"status": "request_timeout"}
    except (OSError, ValueError):
        pass
    return {"status": "request_failed"}


def latest_sort() -> str:
    return "release" if config_manager.load().get("javdb_app_latest_sort") == "release" else "update"


def _browse_recent(session: Session, page: int, limit: int, timeout: float = 6,
                   *, zone: str = "censored") -> dict:
    # Include the sort in the request cache key, even on page one.
    return _request("browse", session, zone=zone, sort_by=latest_sort(), page=page, limit=limit, timeout=timeout)


def fc2_number(code: str) -> str:
    if not isinstance(code, str):
        return ""
    match = re.fullmatch(r"FC2[\s-]*(?:PPV[\s-]*)?([0-9]{5,7})", code.strip(), re.IGNORECASE)
    return match.group(1) if match else ""


def movie_zone(movie: dict) -> str:
    value = movie.get("movie_type", movie.get("type"))
    zone = {"0": "censored", "1": "uncensored", "2": "western", "3": "fc2"}.get(str(value))
    if zone:
        return zone
    if fc2_number(movie.get("number", "")):
        return "fc2"
    if isinstance(movie.get("uncensored"), bool):
        return "uncensored" if movie["uncensored"] else "censored"
    return ""


def _movie_page(result: dict, limit: int) -> list[dict]:
    rows = result.get("movies")
    if not isinstance(rows, list) or result.get("status", "ok") != "ok":
        return []
    movies = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]:
            movies.setdefault(row["id"], row)
            if len(movies) >= limit:
                break
    return list(movies.values())


def fetch_latest(max_results: int, *, zone: str = "censored", page: int = 1, diagnostics: dict | None = None,
                 timeout: float = LATEST_APP_TIMEOUT) -> list[dict]:
    session = load_session()
    if not session or max_results <= 0:
        if diagnostics is not None:
            diagnostics["app"] = "login_required" if not session else "unavailable"
        return []
    limit = min(max_results, APP_PAGE_SIZE)
    result = _browse_recent(session, page, limit, timeout, zone=zone)
    if diagnostics is not None:
        # The SDK returns no page count. Count raw items before filtering or deduplication.
        if result.get("status") == "ok" and isinstance(result.get("movies"), list):
            diagnostics["has_more"] = len(result["movies"]) >= limit
        diagnostics["app"] = {
            "ok": "ready", "auth_required": "session_expired", "upgrade_required": "upgrade_required",
            "access_restricted": "access_restricted",
        }.get(result.get("status"), "unavailable")
    return _movie_page(result, limit)


def search_page(query: str, zone: str, page: int, limit: int) -> tuple[list[dict], dict]:
    session = load_session()
    if not session:
        return [], {"search_error": "login_required"}
    result = _request("search", session, query=query, zone=zone, page=page, limit=limit,
                      timeout=LATEST_APP_TIMEOUT)
    raw = result.get("movies")
    if result.get("status") != "ok" or not isinstance(raw, list):
        return [], {"search_error": "unavailable"}
    # A smaller server-side cap can look like a final page. Allow a manual
    # continuation unless the response explicitly ends the list or is empty.
    more = result.get("has_more")
    pages = result.get("total_pages")
    if not isinstance(more, bool):
        more = page < pages if type(pages) is int and pages > 0 else True
    movies = _movie_page(result, len(raw))
    ids = sorted(movie["id"] for movie in movies)
    fingerprint = hashlib.sha256(json.dumps(ids).encode()).hexdigest() if ids else ""
    return movies, {"page": page, "has_more": bool(raw) and more, "page_key": fingerprint}


def fetch_search(query: str, max_results: int, *, zone: str = "all") -> list[dict]:
    session = load_session()
    if not session or not query or max_results <= 0:
        return []
    limit = min(max_results, APP_PAGE_SIZE)
    result = _request("search", session, query=query, zone=zone, page=1, limit=limit, timeout=LATEST_APP_TIMEOUT)
    return _movie_page(result, limit)


def fetch_detail(session: Session, movie_id: str) -> dict:
    result = _request("detail", session, movie_id=movie_id, timeout=LATEST_APP_TIMEOUT)
    movie = result.get("movie")
    return movie if result.get("status") == "ok" and isinstance(movie, dict) else {}


def valid_preview_url(url) -> str:
    if not isinstance(url, str):
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if (parts.scheme == "https" and parts.netloc == "javdb.com"
            and re.fullmatch(r"/api/v1/movies/ttm3u8/preview/[0-9]+/[0-9]+/[0-9]+p\.m3u8", parts.path)):
        return url
    return ""


def check_preview(movie_id: str) -> dict:
    if not re.fullmatch(r"[a-zA-Z0-9]{1,32}", movie_id):
        return {"status": "invalid"}
    session = load_session()
    if not session:
        return {"status": "login_required"}
    # Detail already contains the preview URL. Reuse its short-lived response.
    result = _request("detail", session, movie_id=movie_id, timeout=LATEST_APP_TIMEOUT)
    if result.get("status") in ("upgrade_required", "access_restricted"):
        return {"status": result["status"]}
    if result.get("status") == "auth_required":
        return {"status": "session_expired"}
    if result.get("status") != "ok":
        return {"status": "unavailable"}
    movie = result.get("movie")
    if not isinstance(movie, dict) or movie.get("id") != movie_id:
        return {"status": "unavailable"}
    raw = movie.get("preview_video_url")
    if url := valid_preview_url(raw):
        return {"status": "available", "url": url}
    return {"status": "unavailable" if raw else "missing"}


def fetch_magnets(session: Session, movie_id: str) -> dict:
    return _request("magnets", session, movie_id=movie_id, timeout=LATEST_APP_TIMEOUT)


def request_login_challenge() -> dict:
    previous = load_session()
    device_id = previous.device_id if previous else str(uuid4())
    result = _request("captcha", timeout=10, device_id=device_id)
    if result.get("status") != "ok":
        return _auth_failure(result, "captcha_unavailable")

    key, image, lifetime = result.get("captcha_key"), result.get("image"), result.get("expires_in")
    if not isinstance(key, str) or not key or not isinstance(image, str) or not image or type(lifetime) is not int or lifetime <= 0:
        return {"status": "captcha_unavailable", "logged_in": False}

    challenge_id = uuid4().hex
    now = monotonic()
    lifetime = min(lifetime, 300)
    challenge = LoginChallenge(key, device_id, now + lifetime)
    with _challenges_lock:
        for expired_id in [key for key, value in _challenges.items() if value.expires_at <= now]:
            _challenges.pop(expired_id)
        if len(_challenges) >= 32:
            _challenges.pop(next(iter(_challenges)))
        _challenges[challenge_id] = challenge

    return {"status": "captcha_ready", "challenge_id": challenge_id, "image": image, "expires_in": lifetime}


def _auth_failure(result: dict, fallback: str) -> dict:
    status = result.get("status")
    known_failures = {
        "client_unavailable", "route_unavailable", "login_rejected", "login_http_error",
        "login_transport_error", "login_timeout", "request_timeout", "upgrade_required", "captcha_invalid",
        "captcha_expired", "device_store_failed", "access_restricted",
    }
    output = {"status": status if status in known_failures else fallback, "logged_in": False}
    if status == "login_http_error" and isinstance(result.get("http_status"), int):
        output["http_status"] = result["http_status"]
    return output


def login_and_test(username: str, password: str, challenge_id: str = "", captcha: str = "") -> dict:
    username = username.strip()
    if not username or not password or len(username) > 254 or len(password) > 1024:
        return {"status": "credentials_required", "logged_in": False}
    captcha = captcha.strip()
    if len(challenge_id) != 32 or not captcha or len(captcha) > 16:
        return {"status": "captcha_required", "logged_in": False}
    with _challenges_lock:
        challenge = _challenges.pop(challenge_id, None)
    if challenge is None or challenge.expires_at <= monotonic():
        return {"status": "captcha_expired", "logged_in": False}

    result = _request(
        "login", timeout=14, username=username, password=password,
        device_id=challenge.device_id, captcha=captcha, captcha_key=challenge.key,
    )
    if result.get("status") != "ok":
        return _auth_failure(result, "login_failed")
    session = _valid_session(result.get("host"), challenge.device_id, result.get("token"), username)
    if not session:
        return {"status": "login_failed", "logged_in": False}
    try:
        with _request_lock:
            _save_session(session)
            _responses.clear()
            _blocked.clear()
    except OSError:
        return {"status": "session_save_failed", "logged_in": False}
    return {"status": "ready", "logged_in": True}


def probe_app_api() -> dict:
    current = load_session()
    result = _request(
        "probe", timeout=8, device_id=current.device_id if current else str(uuid4()),
        host=current.host if current else "",
    )
    status = result.get("status")
    if status == "route_ok":
        return {"status": status, "host": result.get("host", ""), "elapsed_ms": result.get("elapsed_ms", 0)}
    known = ("client_unavailable", "request_timeout", "upgrade_required", "device_store_failed")
    return {"status": status if status in known else "route_unavailable"}


def check_app_api() -> dict:
    session = load_session()
    if not session:
        return {"status": "login_required", "logged_in": False}
    status = _request("check", session).get("status")
    if status != "ok":
        return {
            "status": {
                "client_unavailable": "client_unavailable", "auth_required": "session_expired",
                "upgrade_required": "upgrade_required", "device_store_failed": "device_store_failed",
                "access_restricted": "access_restricted",
            }.get(status, "auth_unavailable"),
            "logged_in": False,
        }
    return {"status": "ready", "logged_in": True}
