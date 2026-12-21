"""
详情缓存（V1.4.5）：按条目 url 缓存 enrich 抓到的详情（演员/标签/简介/样品图/磁力…）。

内存 + 磁盘两级（与封面缓存同理），供 enrich() 统一使用，于是三处共享同一份缓存：
  - 前台浏览/翻页时后台预抓的当前页详情；
  - 用户点开单条详情按需补抓；
  - 下载完成后刮削时按 url 回源补全。
即「后台已抓过的内容，刮削直接拿；没抓过才回源」。url 天然是每个条目的唯一编号。

详情数据相对静态，默认缓存 7 天（DETAIL_CACHE_TTL_DAYS 覆盖）。失败结果不缓存以便重试。
"""
import os
import json
import time
import hashlib
import re
from threading import Lock
from pathlib import Path
from typing import Optional

_DIR = Path(os.getenv("CONFIG_DIR", "/config")) / "detailcache"
_TTL = float(os.getenv("DETAIL_CACHE_TTL_DAYS", "7")) * 86400
_mem: dict[str, tuple[float, dict]] = {}
_MEM_MAX = 600


def _key(url: str) -> str:
    return hashlib.sha256((url or "").encode("utf-8")).hexdigest()


# Existing files are named by URL hash. Index only URL hints, never expose
# another session's data. The caller still reads through the scoped cache key.
_index_dir = None
_by_code = {}
_index_lock = Lock()
_scan_lock = Lock()


def _code_key(code: str) -> str:
    value = re.sub(r"[^A-Z0-9]", "", code.upper())
    return re.sub(r"^FC2(?:PPV)?([0-9]{5,7})$", r"FC2PPV\1", value)


def _index_detail(index, data):
    if not isinstance(data, dict) or not data.get("detail_loaded"):
        return
    code, url = data.get("code"), data.get("url")
    if isinstance(code, str) and isinstance(url, str) and code and url:
        index.setdefault(_code_key(code), set()).add(url)


def urls_for_code(code: str) -> list[str]:
    """Build once on a worker thread. Revalidate TTL and identity on every read."""
    global _index_dir, _by_code
    # The disk scan may be slow on a NAS. Don't hold the write lock while reading.
    with _scan_lock:
        if _index_dir != _DIR:
            index = {}
            cutoff = time.time() - _TTL
            try:
                for path in _DIR.glob("*.json"):
                    try:
                        if path.stat().st_mtime > cutoff:
                            _index_detail(index, json.loads(path.read_text(encoding="utf-8")))
                    except (OSError, ValueError):
                        continue
            except OSError:
                pass
            with _index_lock:
                for stamp, data in list(_mem.values()):
                    if stamp > cutoff:
                        _index_detail(index, data)
                _by_code, _index_dir = index, _DIR
        with _index_lock:
            return sorted(_by_code.get(_code_key(code), ()))


def get(url: str) -> Optional[dict]:
    if not url:
        return None
    now = time.time()
    hit = _mem.get(url)
    if hit and now - hit[0] < _TTL:
        return hit[1]
    f = _DIR / f"{_key(url)}.json"
    try:
        stamp = f.stat().st_mtime
        if now - stamp < _TTL:
            data = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            _mem[url] = (stamp, data)
            return data
    except Exception:
        pass
    return None


def put(url: str, data: dict) -> None:
    if not url or not isinstance(data, dict):
        return
    if len(_mem) >= _MEM_MAX:
        _mem.pop(next(iter(_mem)), None)
    _mem[url] = (time.time(), data)
    with _index_lock:
        if _index_dir == _DIR:
            _index_detail(_by_code, data)
    try:
        _DIR.mkdir(parents=True, exist_ok=True)
        f = _DIR / f"{_key(url)}.json"
        tmp = f.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(f)
    except Exception:
        pass


def discard(url: str) -> None:
    """Remove a detail entry that failed a later identity check."""
    if not url:
        return
    _mem.pop(url, None)
    try:
        (_DIR / f"{_key(url)}.json").unlink(missing_ok=True)
    except Exception:
        pass
