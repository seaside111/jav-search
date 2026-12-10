"""Read JavDB App API data through the backend's javdb-cli session."""

import json
from pathlib import Path
import shutil
import subprocess
from time import perf_counter

LATEST_APP_TIMEOUT = 5.0


def _run_cli(executable: str, *arguments: str, timeout: float = 12) -> bytes:
    result = subprocess.run(
        [executable, *arguments],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=False,
    )
    return result.stdout if result.returncode == 0 else b""


def _read_cli_json(executable: str, *arguments: str, timeout: float = 12) -> dict:
    flags = list(arguments)
    flags.insert(flags.index("--") if "--" in flags else len(flags), "--json")
    raw = _run_cli(executable, *flags, timeout=timeout)
    data = json.loads(raw) if raw else {}
    return data if isinstance(data, dict) else {}


def _browse_recent(executable: str, page: int, limit: int, timeout: float = 12,
                   *, zone: str = "censored") -> dict:
    return _read_cli_json(
        executable, "browse", "--zone", zone, "--sort", "update",
        "--order", "desc", "--page", str(page), "--limit", str(limit), timeout=timeout,
    )


def logged_in_cli() -> str | None:
    executable = shutil.which("javdb")
    if executable:
        try:
            accounts = _run_cli(executable, "auth", "list", timeout=1)
            if any(line.startswith(b"*\t") and line.endswith(b"\thas_token=true")
                   for line in accounts.splitlines()):
                return executable
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


def movie_zone(movie: dict) -> str:
    value = movie.get("movie_type")
    zone = {"0": "censored", "1": "uncensored", "2": "western", "3": "fc2"}.get(str(value))
    if zone:
        return zone
    if isinstance(movie.get("uncensored"), bool):
        return "uncensored" if movie["uncensored"] else "censored"
    return ""


def _collect_movies(fetch_page, max_results: int, deadline: float) -> list[dict]:
    movies = {}
    page_limit = min(40, max_results)
    try:
        for page in range(1, max_results + 1):
            remaining = deadline - perf_counter()
            if remaining <= 0:
                break
            result = fetch_page(page, page_limit, remaining)
            rows = result.get("movies")
            if not isinstance(rows, list):
                return []
            count = len(movies)
            for row in rows:
                if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]:
                    movies.setdefault(row["id"], row)
            if len(movies) >= max_results:
                return list(movies.values())[:max_results]
            if len(movies) == count:
                break
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    return list(movies.values())


def fetch_latest(max_results: int, *, zone: str = "censored") -> list[dict]:
    deadline = perf_counter() + LATEST_APP_TIMEOUT
    executable = logged_in_cli()
    if not executable or max_results <= 0:
        return []
    return _collect_movies(
        lambda page, limit, remaining: _browse_recent(executable, page, limit, remaining, zone=zone),
        max_results, deadline,
    )


def fetch_search(query: str, max_results: int) -> list[dict]:
    # The CLI auto-detects URLs and file paths as reverse image search inputs.
    if not query or "/" in query or "\\" in query or "\x00" in query:
        return []
    try:
        if Path(query).is_file():
            return []
    except OSError:
        return []
    deadline = perf_counter() + LATEST_APP_TIMEOUT
    executable = logged_in_cli()
    if not executable or max_results <= 0:
        return []

    def search(zone, page, limit, remaining):
        return _read_cli_json(
            executable, "search", "--type", "movie", "--zone", zone,
            "--page", str(page), "--limit", str(limit), "--", query, timeout=remaining,
        )

    movies = _collect_movies(
        lambda page, limit, remaining: search("all", page, limit, remaining),
        max_results, deadline - 1.5,
    )
    unknown = {movie["id"]: movie for movie in movies if not movie_zone(movie)}
    zone_ids = {}
    for zone in ("censored", "uncensored"):
        remaining = deadline - perf_counter()
        if not unknown or remaining <= 0:
            break
        try:
            rows = search(zone, 1, min(max_results, 40), remaining).get("movies")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            break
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


def fetch_detail(executable: str, movie_id: str) -> dict:
    try:
        return _read_cli_json(executable, "detail", "--id", "--magnets", movie_id, timeout=LATEST_APP_TIMEOUT)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}


def check_app_api() -> dict:
    executable = shutil.which("javdb")
    if executable is None:
        return {"status": "cli_missing", "logged_in": False}

    try:
        auth = _read_cli_json(executable, "auth", "check")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"status": "auth_unavailable", "logged_in": False}
    if auth.get("ok") is not True:
        return {"status": "auth_unavailable", "logged_in": False}

    start = perf_counter()
    try:
        result = _browse_recent(executable, 1, 40)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        result = {}
    movies = result.get("movies")
    if not isinstance(movies, list):
        return {"status": "list_unavailable", "logged_in": True}
    return {
        "status": "ready" if movies else "list_empty",
        "logged_in": True,
        "count": len(movies),
        "elapsed_ms": round((perf_counter() - start) * 1000),
    }
