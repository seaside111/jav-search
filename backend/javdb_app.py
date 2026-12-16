"""Own JavDB App API authentication and requests for JAV Search."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from threading import Lock
from time import monotonic, perf_counter
from urllib.parse import urlsplit
from uuid import uuid4

import config_manager

LATEST_APP_TIMEOUT = 5.0
ZONES = ("censored", "uncensored")
TEST_ZONES = (*ZONES, "fc2")
UPGRADE_RETRY_SECONDS = 300
_upgrade_until = 0.0
_upgrade_lock = Lock()
_device_init_lock = Lock()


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
        data = json.loads(_session_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return _valid_session(data.get("host"), data.get("device_id"), data.get("token"), data.get("username"))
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
            json.dump(asdict(session), handle)
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def clear_session() -> dict:
    try:
        _session_path().unlink(missing_ok=True)
    except OSError:
        return {"status": "session_save_failed", "logged_in": bool(load_session())}
    return {"status": "login_required", "logged_in": False}


def _client_path() -> Path:
    suffix = ".exe" if os.name == "nt" else ""
    return Path(__file__).with_name("javdb-app-client" + suffix)


def _request(operation: str, session: Session | None = None, *, timeout: float = 6, **fields) -> dict:
    # One protocol rejection can otherwise trigger a failed subprocess per movie.
    # Manual checks and login attempts always reach the service.
    global _upgrade_until
    with _upgrade_lock:
        if operation in ("browse", "search", "detail", "preview") and monotonic() < _upgrade_until:
            return {"status": "upgrade_required"}
    result = _run_client(operation, session, timeout=timeout, **fields)
    with _upgrade_lock:
        if result.get("status") == "upgrade_required":
            _upgrade_until = monotonic() + UPGRADE_RETRY_SECONDS
        elif operation in ("check", "login", "probe") and result.get("status") in ("ok", "route_ok"):
            _upgrade_until = 0.0
    return result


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
    # Concurrent cold starts (e.g. existing sessions after upgrade) must share
    # the first registration. Once the SDK has saved it, queries run in parallel.
    deadline = monotonic() + timeout
    try:
        initializing = not device_path.is_file()
    except OSError:
        return {"status": "device_store_failed"}
    if initializing and not _device_init_lock.acquire(timeout=timeout):
        return {"status": "request_timeout"}
    try:
        timeout = deadline - monotonic()
        if timeout <= 0:
            return {"status": "request_timeout"}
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
    finally:
        if initializing:
            _device_init_lock.release()
    return {"status": "request_failed"}


def _browse_recent(session: Session, page: int, limit: int, timeout: float = 6,
                   *, zone: str = "censored") -> dict:
    return _request("browse", session, zone=zone, page=page, limit=limit, timeout=timeout)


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


def _collect_movies(fetch_page, max_results: int, deadline: float) -> list[dict]:
    movies = {}
    page_limit = min(40, max_results)
    for page in range(1, max_results + 1):
        remaining = deadline - perf_counter()
        if remaining <= 0:
            break
        rows = fetch_page(page, page_limit, remaining).get("movies")
        if not isinstance(rows, list):
            break
        count = len(movies)
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]:
                movies.setdefault(row["id"], row)
        if len(movies) >= max_results:
            return list(movies.values())[:max_results]
        if len(movies) == count:
            break
    return list(movies.values())


def fetch_latest(max_results: int, *, zone: str = "censored", diagnostics: dict | None = None,
                 timeout: float = LATEST_APP_TIMEOUT) -> list[dict]:
    session = load_session()
    if not session or max_results <= 0:
        if diagnostics is not None:
            diagnostics["app"] = "login_required" if not session else "unavailable"
        return []

    def fetch_page(page, limit, remaining):
        result = _browse_recent(session, page, limit, remaining, zone=zone)
        if diagnostics is not None:
            status = result.get("status")
            diagnostics["app"] = {
                "ok": "ready", "auth_required": "session_expired", "upgrade_required": "upgrade_required",
            }.get(status, "unavailable")
        return result

    return _collect_movies(fetch_page, max_results, perf_counter() + timeout)


def fetch_search(query: str, max_results: int, *, zone: str = "all") -> list[dict]:
    session = load_session()
    if not session or not query or max_results <= 0:
        return []
    deadline = perf_counter() + LATEST_APP_TIMEOUT

    def search(zone, page, limit, remaining):
        return _request("search", session, query=query, zone=zone, page=page, limit=limit, timeout=remaining)

    if zone != "all":
        return _collect_movies(lambda page, limit, remaining: search(zone, page, limit, remaining), max_results, deadline)
    movies = _collect_movies(lambda page, limit, remaining: search("all", page, limit, remaining), max_results, deadline - 1.5)
    unknown = {movie["id"]: movie for movie in movies if not movie_zone(movie)}
    zone_ids = {}
    for zone in ZONES:
        remaining = deadline - perf_counter()
        if not unknown or remaining <= 0:
            break
        rows = search(zone, 1, min(max_results, 40), remaining).get("movies")
        if isinstance(rows, list):
            zone_ids[zone] = {
                row["id"] for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)
            }
    if len(zone_ids) == 2:
        for zone, ids in zone_ids.items():
            other = "uncensored" if zone == "censored" else "censored"
            for movie_id in (ids - zone_ids[other]) & unknown.keys():
                unknown[movie_id]["_verified_zone"] = zone
    return movies


def fetch_detail(session: Session, movie_id: str) -> dict:
    result = _request("detail", session, movie_id=movie_id, timeout=LATEST_APP_TIMEOUT)
    movie = result.get("movie")
    return movie if isinstance(movie, dict) else {}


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
    result = _request("preview", session, movie_id=movie_id, timeout=LATEST_APP_TIMEOUT)
    if result.get("status") == "upgrade_required":
        return {"status": "upgrade_required"}
    if result.get("status") == "auth_required":
        return {"status": "session_expired"}
    if result.get("status") != "ok":
        return {"status": "unavailable"}
    raw = result.get("url")
    if url := valid_preview_url(raw):
        return {"status": "available", "url": url}
    return {"status": "unavailable" if raw else "missing"}


def _test_lists(session: Session) -> dict:
    def check(zone: str) -> dict:
        start = perf_counter()
        response = _browse_recent(session, 1, 20, zone=zone)
        if response.get("status") == "upgrade_required":
            return {"status": "upgrade_required"}
        movies = response.get("movies")
        if not isinstance(movies, list):
            return {"status": "request_failed"}
        return {"status": "ok", "count": len(movies), "elapsed_ms": round((perf_counter() - start) * 1000)}

    with ThreadPoolExecutor(max_workers=len(TEST_ZONES)) as workers:
        zones = dict(zip(TEST_ZONES, workers.map(check, TEST_ZONES)))
    status = "ready" if any(zone["status"] == "ok" for zone in zones.values()) else "list_unavailable"
    if any(zone["status"] == "upgrade_required" for zone in zones.values()):
        status = "upgrade_required"
    return {"status": status, "logged_in": True, "zones": zones}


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
        "captcha_expired", "device_store_failed",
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
        _save_session(session)
    except OSError:
        return {"status": "session_save_failed", "logged_in": False}
    return _test_lists(session)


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
            }.get(status, "auth_unavailable"),
            "logged_in": False,
        }
    return _test_lists(session)
