"""
JAV Search — FastAPI 后端主程序
"""
import os
from pathlib import Path
import re
import sys
import json
import time
import hashlib
from typing import Literal, Optional

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response as FastResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr

# 确保 backend 目录在 Python 路径中
sys.path.insert(0, str(Path(__file__).parent))

from scrapers import (
    search, search_app_page, enrich, get_latest, detect_search_mode,
    SEARCH_MODE_CODE, SEARCH_MODE_ACTOR, SEARCH_MODE_KEYWORD,
)
from scrapers import javdb as javdb_scraper
from scrapers import fc2 as fc2_scraper
from translator import (
    TRANSLATION_SECRET_FIELDS, translate, translation_models, translation_provider_config,
)
from config_manager import load as load_config, save as save_config, MAX_RESULTS_HARD_CAP
import jackett
from jackett import search_jackett
from scrapers._sukebei import search_sukebei
import qbittorrent
import downloader
import intake
import logbus
import library
import actor_scraper
import auth
import logging
from javdb_app import (APP_PAGE_SIZE, app_status, check_app_api, check_preview, clear_session, load_session,
                       login_and_test, probe_app_api, request_login_challenge)
from javdb_preview import serve_resource, start_playback

_VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"
try:
    _IMAGE_VERSION = _VERSION_FILE.read_text(encoding="utf-8").strip()
except (OSError, UnicodeError):
    _IMAGE_VERSION = "1.4.7.13"
APP_VERSION = _IMAGE_VERSION.lstrip("vV") or "1.4.7.13"
# 版本更新检测用的 GitHub 仓库（owner/repo）
GITHUB_REPO = "seaside111/jav-search"


# ── 抑制 uvicorn「Invalid HTTP request received.」噪声日志 ──────────────────
# 该警告来自 uvicorn 协议层（logger=uvicorn.error），当端口收到非 HTTP/1.x 字节时触发：
# 典型是 HTTPS/TLS 握手打到明文端口、HTTP/2 preface、或公网扫描机器人乱发字节（VPS 0.0.0.0 暴露）。
# 与本应用逻辑无关、纯噪声，且 --no-access-log 管不到它。这里加日志过滤器丢弃该条，保持日志干净。
# 根治仍建议在网络层处理：别把明文端口直接暴露公网（防火墙/反代/绑 127.0.0.1）。
class _DropInvalidHTTPNoise(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            return "Invalid HTTP request received" not in record.getMessage()
        except Exception:
            return True


logging.getLogger("uvicorn.error").addFilter(_DropInvalidHTTPNoise())

app = FastAPI(title="JAV Search", version=APP_VERSION)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# 媒体库刮削路由（手动扫描/刮削 + 监控状态）
app.include_router(library.router)
app.include_router(actor_scraper.router)


@app.on_event("startup")
async def _on_startup():
    # 按配置初始化日志详略
    try:
        logbus.set_verbose(load_config().get("log_verbose", True))
    except Exception:
        pass
    # 按配置拉起后台刮削监控
    print(f"[启动] JAV Search {APP_VERSION} 启动完成，初始化刮削监控…", flush=True)
    try:
        library.start_monitor()
    except Exception as e:
        print(f"[启动] 刮削监控启动失败: {e}", flush=True)
    try:
        actor_scraper.start_directory_monitor()
    except Exception as e:
        print(f"[启动] JavDB 演员目录低频任务启动失败: {e}", flush=True)
    try:
        actor_scraper.start_emby_retry_monitor()
    except Exception as e:
        print(f"[启动] Emby 演员头像延迟重试启动失败: {e}", flush=True)
    # 推送入库轮询：磁力下完即删（保留文件）+ 给在库种子补记内容名供刮削按名匹配
    try:
        intake.start_poller(load_config)
    except Exception as e:
        print(f"[启动] 推送入库轮询启动失败: {e}", flush=True)
    try:
        import asyncio as _asyncio
        _asyncio.create_task(qbittorrent.ensure_trackers_fresh(load_config()))
    except Exception as e:
        print(f"[启动] Tracker 列表预热失败: {e}", flush=True)

# ──────────────────────────────────────────────
# 认证：放行白名单 + Cookie 校验中间件
# ──────────────────────────────────────────────
# 不需要登录即可访问的路径
_AUTH_WHITELIST = {"/login", "/api/login", "/api/health", "/api/auth/status"}


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    # 认证未启用：直接放行
    if not auth.AUTH_ENABLED:
        return await call_next(request)

    path = request.url.path

    # 白名单路径放行
    if path in _AUTH_WHITELIST:
        return await call_next(request)

    # 静态资源（如有）放行
    if path.startswith("/static") or path.startswith("/favicon"):
        return await call_next(request)

    # 校验 cookie 中的会话 token
    token = request.cookies.get(auth.COOKIE_NAME, "")
    if auth.verify_token(token):
        return await call_next(request)

    # 未通过：API 返回 401 JSON，页面请求重定向到 /login
    if path.startswith("/api/"):
        return JSONResponse(status_code=401, content={"detail": "未登录或会话已过期", "auth_required": True})
    else:
        return HTMLResponse(
            content='<meta http-equiv="refresh" content="0; url=/login">',
            status_code=200,
        )


class LoginRequest(BaseModel):
    username: str
    password: str


@app.post("/api/login")
async def api_login(req: LoginRequest):
    if not auth.AUTH_ENABLED:
        return {"success": True, "auth_enabled": False}
    if auth.verify_credentials(req.username, req.password):
        token = auth.create_token()
        resp = JSONResponse(content={"success": True})
        resp.set_cookie(
            key=auth.COOKIE_NAME,
            value=token,
            max_age=auth.SESSION_TTL,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return resp
    return JSONResponse(status_code=401, content={"success": False, "detail": "账号或密码错误"})


@app.post("/api/logout")
async def api_logout():
    resp = JSONResponse(content={"success": True})
    resp.delete_cookie(key=auth.COOKIE_NAME, path="/")
    return resp


@app.get("/api/auth/status")
async def api_auth_status(request: Request):
    if not auth.AUTH_ENABLED:
        return {"auth_enabled": False, "logged_in": True}
    token = request.cookies.get(auth.COOKIE_NAME, "")
    return {"auth_enabled": True, "logged_in": auth.verify_token(token)}


# ──────────────────────────────────────────────
# 数据模型
# ──────────────────────────────────────────────

class SearchRequest(BaseModel):
    page: int = Field(default=1, ge=1, le=MAX_RESULTS_HARD_CAP)
    query: str
    mode: Optional[str] = "auto"   # auto | code | actor | keyword
    sources: Optional[list[str]] = None
    search_source: Literal["all", "javbus", "javdb_web", "javdb_api", "fc2", "avsox", "avmoo", "dmm"] = "all"
    max_results: Optional[int] = None  # 覆盖配置中的上限（受硬上限约束）


class DetailItem(BaseModel):
    url: str
    source: str
    code: Optional[str] = None


class DetailsRequest(BaseModel):
    items: list[DetailItem]        # App API 只接受用户打开的单条详情
    app_only: bool = False  # Legacy background requests never fetch App data.
    opened: bool = False
    javdb_web: bool = False


class ResolveDetailRequest(BaseModel):
    code: str
    source: str
    url: Optional[str] = None
    opened: bool = False


class TranslateRequest(BaseModel):
    text: str
    # 为空时由后端读取 default_translate_provider；前端无需维护渠道状态。
    provider: Optional[str] = None
    from_lang: str = "auto"
    to_lang: str = "zh"


class TranslationSettingsRequest(BaseModel):
    provider: str
    settings: dict[str, str]
    timeout_seconds: int = 30


class JackettSearchRequest(BaseModel):
    query: str                     # 通常填番号
    indexers: Optional[str] = None # 覆盖配置中的 indexers


class ConfigUpdateRequest(BaseModel):
    # 注意：所有字段默认必须是 None。保存接口用 req.dict(exclude_none=True) 合并，
    # 只有 None 才会被排除。若默认给 "" / "baidu" / 12 之类的非 None 值，则当某个
    # 设置页保存时未提交这些字段，Pydantic 会用默认值填上，
    # exclude_none 排不掉，从而把用户已存的 proxy / jackett / 翻译密钥等悄悄清空。
    proxy: Optional[str] = None
    sources: Optional[list[str]] = None
    dmm_api_id: Optional[str] = None
    dmm_affiliate_id: Optional[str] = None
    # V1.4.2 JavDB 反爬增强
    javdb_flaresolverr_url: Optional[str] = None
    javdb_flaresolverr_use_proxy: Optional[bool] = None
    javdb_cookie: Optional[str] = None
    javdb_prefetch_extras: Optional[bool] = None
    javdb_app_enabled: Optional[bool] = None
    javdb_app_latest_sort: Optional[Literal["update", "release"]] = None
    # V1.4.3 FC2 数据源
    fc2_flaresolverr_url: Optional[str] = None
    fc2_flaresolverr_use_proxy: Optional[bool] = None
    fc2_cookie: Optional[str] = None
    fc2_missav_enabled: Optional[bool] = None
    fc2_missav_base: Optional[str] = None
    # V1.4.4 FC2 最新片源抓取页数（前 N 页跨页去重 + 编号降序汇总）
    fc2_latest_pages: Optional[int] = None
    # V1.4.4 FC2 最新优先用 sukebei 发现（更新更快、直连不过盾）
    fc2_latest_use_sukebei: Optional[bool] = None
    # V1.4.4 后台预抓 FC2 最新的 MissAV（标题/封面/样品图，低负担）
    fc2_prefetch_missav: Optional[bool] = None
    fc2_prefetch_count: Optional[int] = None
    baidu_app_id: Optional[str] = None
    baidu_secret_key: Optional[str] = None
    aliyun_access_key_id: Optional[str] = None
    aliyun_access_key_secret: Optional[str] = None
    default_translate_provider: Optional[str] = None
    translate_provider_configs: Optional[dict] = None
    translate_timeout_seconds: Optional[int] = None
    results_per_page: Optional[int] = None
    max_results: Optional[int] = None
    show_latest: Optional[bool] = None
    latest_sources: Optional[list[str]] = None
    latest_per_source: Optional[int] = None
    javdb_latest_mixed: Optional[bool] = None
    latest_limits: Optional[dict] = None
    jackett_enabled: Optional[bool] = None
    jackett_url: Optional[str] = None
    jackett_api_key: Optional[str] = None
    jackett_indexers: Optional[str] = None
    jackett_timeout: Optional[int] = None
    # V1.5 下载器类型
    downloader_type: Optional[str] = None
    magnet_upload_limit_kbps: Optional[int] = None   # 磁力推送单种上传限速(KB/s)
    magnet_delete_completed: Optional[bool] = None    # 磁力链下完后自动删种(保留文件)
    # V1.4 qBittorrent
    qb_url: Optional[str] = None
    qb_username: Optional[str] = None
    qb_password: Optional[str] = None
    qb_save_path: Optional[str] = None
    qb_category: Optional[str] = None
    qb_paused: Optional[bool] = None
    # V1.5 Transmission
    tr_url: Optional[str] = None
    tr_username: Optional[str] = None
    tr_password: Optional[str] = None
    tr_save_path: Optional[str] = None
    tr_category: Optional[str] = None
    # V1.5 日志详略
    log_verbose: Optional[bool] = None
    # V1.4 刮削
    scrape_enabled: Optional[bool] = None
    scrape_multi_enabled: Optional[bool] = None
    scrape_directory_pairs: Optional[list[dict[str, str]]] = None
    scrape_watch_dir: Optional[str] = None
    scrape_output_dir: Optional[str] = None
    scrape_interval: Optional[int] = None
    scrape_settle_seconds: Optional[int] = None
    scrape_stable_checks: Optional[int] = None
    scrape_min_size_mb: Optional[int] = None
    scrape_keep_size_mb: Optional[int] = None
    scrape_translate_enabled: Optional[bool] = None
    scrape_translate_provider: Optional[str] = None
    scrape_move_on_fail: Optional[bool] = None
    # 统一归档设置
    archive_thumbnail: Optional[Literal["keep", "copy", "move", "delete"]] = None
    archive_subtitle: Optional[Literal["keep", "copy", "move"]] = None
    archive_loose_gif: Optional[Literal["keep", "delete"]] = None
    archive_loose_jpg: Optional[Literal["keep", "delete"]] = None
    archive_loose_png_webp: Optional[Literal["keep", "delete"]] = None
    archive_remove_empty: Optional[bool] = None
    archive_mode: Optional[str] = None        # hardlink | copy | move
    archive_by_month: Optional[bool] = None
    scrape_meta_enabled: Optional[bool] = None   # 刮削总开关：改名番号+写NFO/封面
    scrape_organize_enabled: Optional[bool] = None
    scrape_video_rename_enabled: Optional[bool] = None
    scrape_delete_extras: Optional[bool] = None
    scrape_folder_naming: Optional[str] = None
    scrape_folder_title_translate: Optional[bool] = None
    scrape_folder_actor_mode: Optional[str] = None
    scrape_actor_subfolder_naming: Optional[str] = None
    scrape_jacket_artwork_enabled: Optional[bool] = None
    scrape_actor_images_enabled: Optional[bool] = None
    scrape_actor_images_in_movie_dir: Optional[bool] = None
    scrape_actor_thumb_in_nfo: Optional[bool] = None
    scrape_actor_images_dir: Optional[str] = None
    actor_scrape_auto: Optional[bool] = None
    actor_scrape_lookup_by_code: Optional[bool] = None
    actor_scrape_write_nfo: Optional[bool] = None
    actor_scrape_sources: Optional[list[str]] = None
    actor_scrape_cache_dir: Optional[str] = None
    actor_scrape_interval_seconds: Optional[float] = None
    actor_javdb_directory_enabled: Optional[bool] = None
    actor_javdb_directory_interval_hours: Optional[float] = None
    emby_url: Optional[str] = None
    emby_api_key: Optional[str] = None
    emby_media_root: Optional[str] = None
    emby_actor_sync_enabled: Optional[bool] = None
    public_trackers: Optional[str] = None
    public_trackers_auto_update: Optional[bool] = None
    archive_enabled: Optional[bool] = None       # 归档总开关：成品放归档目录


# ──────────────────────────────────────────────
# API 路由
# ──────────────────────────────────────────────

@app.get("/api/health")
async def health():
    return {"status": "ok", "version": APP_VERSION}


# ──────────────────────────────────────────────
# 版本检测：当前版本 vs GitHub 最新 release（带缓存，可走代理）
# ──────────────────────────────────────────────
# 内存缓存：避免频繁打 GitHub API（其匿名限流 60 次/小时）
_version_cache: dict = {"ts": 0.0, "data": None}
_VERSION_TTL = 3600  # 缓存 1 小时


def _parse_semver(tag: str) -> tuple:
    """把 'V1.4.3' / 'v1.4' / '1.4.2.1' 规整成可比较的整数元组。"""
    nums = re.findall(r"\d+", tag or "")
    return tuple(int(n) for n in nums) if nums else (0,)


def _cmp_version(a: str, b: str) -> int:
    """语义化比较：a>b 返回 1，a<b 返回 -1，相等返回 0。短的按 0 补齐。"""
    ta, tb = _parse_semver(a), _parse_semver(b)
    n = max(len(ta), len(tb))
    ta = ta + (0,) * (n - len(ta))
    tb = tb + (0,) * (n - len(tb))
    return (ta > tb) - (ta < tb)


@app.get("/api/version")
async def api_version(force: bool = Query(False, description="是否强制刷新缓存")):
    """
    返回当前版本与 GitHub 最新 release，判断是否有更新。
    后端代理 + 缓存 1 小时，避免浏览器跨域/被限流，群晖内网也能用（经配置代理出网）。
    """
    import time as _time
    now = _time.time()
    if not force and _version_cache["data"] and (now - _version_cache["ts"] < _VERSION_TTL):
        return _version_cache["data"]

    config = load_config()
    proxy = config.get("proxy") or None
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    result = {
        "current": APP_VERSION,
        "latest": "",
        "update_available": False,
        "release_url": f"https://github.com/{GITHUB_REPO}/releases",
        "error": "",
    }
    try:
        async with httpx.AsyncClient(proxy=proxy, timeout=12, follow_redirects=True) as client:
            resp = await client.get(api_url, headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "jav-search-version-check",
            })
        if resp.status_code == 200:
            data = resp.json()
            latest = (data.get("tag_name") or data.get("name") or "").strip()
            result["latest"] = latest
            if data.get("html_url"):
                result["release_url"] = data["html_url"]
            result["update_available"] = bool(latest) and _cmp_version(latest, APP_VERSION) > 0
        else:
            result["error"] = f"GitHub HTTP {resp.status_code}"
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"

    # 仅在成功拿到 latest 时写缓存；失败不缓存，便于下次重试
    if result["latest"]:
        _version_cache.update({"ts": now, "data": result})
    return result


import asyncio as _asyncio
import hashlib as _hashlib

# ── 图片缓存：内存（热）+ 磁盘（持久）两级 ──────────────────────────
# 一级：内存 LRU（最快，进程内）。二级：磁盘持久缓存（容器重启不丢、多用户/多实例共享、
# 命中即零上游请求）。封面是首页最高优先级，两级缓存让冷启动也能秒出。
_img_cache: dict[str, tuple[bytes, str]] = {}
_IMG_CACHE_MAX = 800
_img_disk_tasks: set = set()   # 持有后台落盘任务引用，防止被 GC 提前回收

# 磁盘缓存目录：默认放进已持久化的 CONFIG_DIR 下，现有用户无需改 compose 即生效。
_IMG_DISK_DIR = Path(os.getenv("CONFIG_DIR", "/config")) / "imgcache"
# 磁盘缓存总量上限（MB）：超出按最旧访问时间(LRU)淘汰。可用环境变量覆盖，默认 500MB。
try:
    _IMG_DISK_CACHE_MB = max(0, int(os.getenv("IMG_DISK_CACHE_MB", "500")))
except ValueError:
    _IMG_DISK_CACHE_MB = 500
_IMG_DISK_ENABLED = _IMG_DISK_CACHE_MB > 0
_img_disk_write_counter = 0   # 写入计数：每累计若干次才做一次全量扫描淘汰，避免每写都扫盘

# 图片代理并发上限：封面是首页最高优先级，图片来自 CDN、并发被封风险低，
# 放宽到 18 让「首屏十几张大封面 + 相邻页封面预热」更快齐发（详情样品图共用此闸）。
_img_semaphore = _asyncio.Semaphore(18)

# content-type ↔ 扩展名映射（磁盘文件名用扩展名记录类型，读回时还原 content-type）
_CTYPE_EXT = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png",
              "image/webp": "webp", "image/gif": "gif", "image/avif": "avif"}
_EXT_CTYPE = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp",
              "gif": "image/gif", "avif": "image/avif"}


def _valid_image_bytes(data: bytes) -> bool:
    """Reject HTML/challenge/error bodies before they enter the persistent image cache."""
    if not data or len(data) < 12:
        return False
    return bool(
        data.startswith(b"\xff\xd8\xff")
        or data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith((b"GIF87a", b"GIF89a"))
        or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
        or (len(data) >= 12 and data[4:8] == b"ftyp"
            and data[8:12] in (b"avif", b"avis", b"mif1", b"msf1"))
    )


def _img_disk_path(url: str, ctype: str = "") -> Path:
    """URL → 磁盘缓存文件路径（sha256 命名，扩展名记录 content-type）。"""
    h = _hashlib.sha256(url.encode("utf-8")).hexdigest()
    ext = _CTYPE_EXT.get((ctype or "").split(";")[0].strip().lower(), "jpg")
    return _IMG_DISK_DIR / f"{h}.{ext}"


def _img_disk_find(url: str) -> Optional[Path]:
    """按 URL 找已落盘的缓存文件（任一已知扩展名命中即可）。"""
    if not _IMG_DISK_ENABLED:
        return None
    h = _hashlib.sha256(url.encode("utf-8")).hexdigest()
    for ext in _EXT_CTYPE:
        p = _IMG_DISK_DIR / f"{h}.{ext}"
        if p.exists():
            return p
    return None


def _img_disk_get_sync(url: str) -> Optional[tuple[bytes, str]]:
    """磁盘命中则读出 (bytes, content-type)，并更新访问时间(LRU)。阻塞操作，放线程执行。"""
    try:
        p = _img_disk_find(url)
        if not p:
            return None
        data = p.read_bytes()
        if not _valid_image_bytes(data):
            # Older versions could cache a 200 HTML challenge page as .jpg when
            # the upstream omitted Content-Type. Remove it so this request can refetch.
            try:
                p.unlink()
            except OSError:
                pass
            return None
        ctype = _EXT_CTYPE.get(p.suffix.lstrip(".").lower(), "image/jpeg")
        try:
            os.utime(p, None)   # 触碰 mtime 作为 LRU 近期访问标记
        except OSError:
            pass
        return data, ctype
    except Exception:
        return None


def _img_disk_put_sync(url: str, content: bytes, ctype: str) -> None:
    """原子写入磁盘缓存，并按需触发 LRU 淘汰。阻塞操作，放线程执行。"""
    global _img_disk_write_counter
    if not _IMG_DISK_ENABLED or not content:
        return
    try:
        _IMG_DISK_DIR.mkdir(parents=True, exist_ok=True)
        p = _img_disk_path(url, ctype)
        tmp = p.with_suffix(p.suffix + f".tmp{os.getpid()}")
        tmp.write_bytes(content)
        os.replace(tmp, p)   # 原子替换，避免并发下读到半截文件
        _img_disk_write_counter += 1
        # 每累计 50 次写入做一次全量扫描淘汰（摊薄扫盘开销）
        if _img_disk_write_counter >= 50:
            _img_disk_write_counter = 0
            _img_disk_evict_sync()
    except Exception:
        pass


def _img_mem_put(url: str, content: bytes, ctype: str) -> None:
    """写入内存 LRU 缓存（满则淘汰最旧）。"""
    if len(_img_cache) >= _IMG_CACHE_MAX:
        _img_cache.pop(next(iter(_img_cache)))
    _img_cache[url] = (content, ctype)


def _img_disk_put_bg(url: str, content: bytes, ctype: str) -> None:
    """后台落盘（fire-and-forget），不阻塞图片响应。"""
    if not _IMG_DISK_ENABLED or not content:
        return
    try:
        t = _asyncio.create_task(_asyncio.to_thread(_img_disk_put_sync, url, content, ctype))
        _img_disk_tasks.add(t)
        t.add_done_callback(_img_disk_tasks.discard)
    except RuntimeError:
        pass


def _img_disk_evict_sync() -> None:
    """磁盘缓存超过上限时，按访问时间(mtime)从旧到新删除直到回落到上限之下。"""
    if not _IMG_DISK_ENABLED:
        return
    try:
        cap = _IMG_DISK_CACHE_MB * 1024 * 1024
        files = []
        total = 0
        with os.scandir(_IMG_DISK_DIR) as it:
            for e in it:
                if not e.is_file():
                    continue
                try:
                    st = e.stat()
                except OSError:
                    continue
                files.append((st.st_mtime, st.st_size, e.path))
                total += st.st_size
        if total <= cap:
            return
        files.sort()   # 最旧访问的在前
        for _mtime, size, path in files:
            if total <= cap:
                break
            try:
                os.remove(path)
                total -= size
            except OSError:
                pass
    except Exception:
        pass


def _img_referer_candidates(url: str) -> list[str]:
    """
    返回按优先级排列的 Referer 候选。
    防盗链站点（JavBus/JavDB 及其镜像/CDN）需特定站点 Referer；
    若失败再退回「图片自身 origin」与「空 Referer」，覆盖镜像/CDN 差异。
    """
    from urllib.parse import urlparse
    p = urlparse(url)
    host = (p.netloc or "").lower()
    origin = f"{p.scheme}://{p.netloc}/"

    site = None
    # JavBus 及其常见镜像/图床
    if any(k in host for k in ("javbus", "buscdn", "seedmm", "dmmsee", "busfan")):
        site = "https://www.javbus.com/"
    elif "javdb" in host or "c1ne" in host:
        site = "https://javdb.com/"
    elif "dmm" in host or "fanza" in host:
        site = "https://www.dmm.co.jp/"
    # MissAV 系 CDN（封面 fourhoi、逐帧样品图 nineyu/surrit/sixyik 等）有防盗链，
    # 需带 missav 域名作 Referer 才能取（封面 fourhoi 多数无需，但带上无害）。
    elif any(k in host for k in ("fourhoi", "nineyu", "surrit", "sixyik", "missav")):
        site = "https://missav.ws/"

    cands = []
    for r in (site, origin, ""):
        if r not in cands:
            cands.append(r)
    return cands


async def fetch_image_cached(url: str, *, proxy_only: bool = False) -> Optional[tuple[bytes, str]]:
    """取图片：内存缓存 → 磁盘缓存 → 上游抓取（多 Referer + 代理/直连兜底），命中即回填两级缓存。
    返回 (bytes, content-type)；彻底失败返回 None。

    /api/img（首页/详情封面、样品图）与刮削写封面共用本函数，确保：
      ① 刮削直接复用首页浏览时已缓存的封面（命中即零上游请求，不再按地址重下）；
      ② 缓存未命中需回源时，也走同一套防盗链抓取逻辑（修复 FC2 等封面因 Referer 错误下载失败）。"""
    if not url or not url.startswith("http"):
        return None

    # 一级：内存缓存命中（最快）
    if url in _img_cache:
        return _img_cache[url]

    # 二级：磁盘持久缓存命中（容器重启不丢、多用户共享；命中即零上游请求）
    disk = await _asyncio.to_thread(_img_disk_get_sync, url)
    if disk:
        _img_mem_put(url, disk[0], disk[1])   # 回填内存，下次走一级
        return disk

    config = load_config()
    proxy = config.get("proxy") or None

    base_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    referers = _img_referer_candidates(url)
    # 先用配置代理，再直连兜底（部分 CDN 直连可达、代理反而失败）
    proxy_opts = [proxy, None] if proxy and not proxy_only else [proxy]

    # 并发上限 + 单次较短超时：失败快速放行让浏览器自然重试，避免请求堆积拖死整页
    async with _img_semaphore:
        # 再次检查缓存（排队期间可能已被其它请求填充）
        if url in _img_cache:
            return _img_cache[url]
        for pxy in proxy_opts:
            try:
                async with httpx.AsyncClient(proxy=pxy, timeout=12, follow_redirects=True) as client:
                    for ref in referers:
                        headers = dict(base_headers)
                        if ref:
                            headers["Referer"] = ref
                        try:
                            resp = await client.get(url, headers=headers)
                        except Exception:
                            continue
                        ctype = resp.headers.get("content-type", "")
                        # 必须是 200 且确实是图片（防盗链常返回 HTML 验证页）
                        if resp.status_code == 200 and _valid_image_bytes(resp.content) and \
                           (ctype.startswith("image/") or "image" in ctype or not ctype):
                            content = resp.content
                            ctype = ctype or "image/jpeg"
                            _img_mem_put(url, content, ctype)     # 内存（热）
                            _img_disk_put_bg(url, content, ctype)  # 磁盘（持久，后台落盘）
                            return content, ctype
            except Exception:
                continue
    return None


@app.get("/api/img")
async def api_img_proxy(url: str = Query(..., description="原始图片 URL"), proxy_only: bool = False):
    """
    图片代理 — 带正确 Referer 抓取封面绕过防盗链，再转发给浏览器。
    V1.3：多 Referer 候选 + 代理/直连兜底，兼容 JavBus 镜像、CDN、不同地区。
    """
    if not url or not url.startswith("http"):
        raise HTTPException(status_code=400, detail="无效的图片地址")

    got = await fetch_image_cached(url, proxy_only=True) if proxy_only else await fetch_image_cached(url)
    if got:
        return Response(content=got[0], media_type=got[1],
                        headers={"Cache-Control": "public, max-age=86400"})
    raise HTTPException(status_code=404, detail="图片获取失败")


@app.post("/api/search")
async def api_search(req: SearchRequest):
    """
    列表级搜索（V1.3）：只抓列表页，快速返回卡片级条目（可达 300-500 条）。
    详情（演员/标签/导演/简介）通过 /api/details 按需补全。
    """
    if not req.query or not req.query.strip():
        raise HTTPException(status_code=400, detail="搜索词不能为空")

    config = load_config()
    proxy = config.get("proxy") or None
    enabled = config.get("sources", ["javbus", "javdb"])
    sources = req.sources or enabled
    selected = req.search_source
    if req.page != 1 and selected != "javdb_api":
        raise HTTPException(status_code=400, detail="仅单选 JavDB API 支持远程翻页")
    if selected != "all":
        source = "javdb" if selected in ("javdb_api", "javdb_web") else selected
        if source not in enabled:
            raise HTTPException(status_code=400, detail="该搜索来源已停用，请重新选择")
        sources = [source]
    if selected == "javdb_api" and not config.get("javdb_app_enabled"):
        raise HTTPException(status_code=400, detail="请先在设置中启用 JavDB App API")
    max_results = int(req.max_results or config.get("max_results", 300))
    max_results = max(1, min(max_results, MAX_RESULTS_HARD_CAP))

    # 自动检测模式
    mode = req.mode
    if mode == "auto" or not mode:
        mode = detect_search_mode(req.query.strip())
        if selected == "javdb_api" and mode == SEARCH_MODE_ACTOR:
            mode = SEARCH_MODE_KEYWORD
    if selected == "javdb_api" and mode == SEARCH_MODE_ACTOR:
        raise HTTPException(status_code=400, detail="此处 JavDB API 按影片搜索，按演员查找请选 JavDB 网页")

    page_info = {}
    try:
        if selected == "javdb_api":
            results, page_info = await search_app_page(req.query.strip(), mode, max_results, req.page)
            page_info["max_results"] = max_results
            if req.page >= MAX_RESULTS_HARD_CAP or (req.page == 1 and len(results) >= max_results):
                page_info["has_more"] = False
        else:
            results = await search(
                query=req.query.strip(), mode=mode, proxy=proxy, sources=sources,
                max_results=max_results, interactive=selected == "all",
            )
        if selected == "javdb_web":
            for row in results:
                row["javdb_web"] = True
        return {
            **page_info,
            "success": not page_info.get("search_error"),
            "mode": mode,
            "javdb_app_status": app_status() if config.get("javdb_app_enabled") else "",
            "total": len(results),
            "results": results,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"搜索失败: {str(e)}")


@app.post("/api/details")
async def api_details(req: DetailsRequest):
    """
    按需补全详情。App API 仅允许点开单条影片，其他模式可按页补全。
    服务端并发抓取各自来源的详情页并返回（与输入顺序一致，失败项为 null）。
    详情缓存在 scrapers.enrich 内部统一处理（按 url 缓存，前台预抓/点开/刮削回源共享），
    故命中缓存的条目直接返回、不重复抓取（尤其 JavDB 经 FlareSolverr 的磁力/样品图）。
    """
    if not req.items:
        return {"success": True, "results": []}
    # 单次最多补全 60 条，避免被滥用
    items = [{"url": it.url, "source": it.source, "code": it.code or ""}
             for it in req.items[:60]]
    config = load_config()
    proxy = config.get("proxy") or None
    try:
        if req.app_only or (config.get("javdb_app_enabled") and (not req.opened or len(req.items) != 1)):
            return {"success": True, "results": [None] * len(items)}
        results = await enrich(items, proxy=proxy, interactive=req.opened and len(req.items) == 1,
                               javdb_web=req.javdb_web)
        return {"success": True, "results": results,
                "javdb_app_status": app_status() if config.get("javdb_app_enabled") else ""}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"详情抓取失败: {str(e)}")


@app.post("/api/details/resolve")
async def api_detail_resolve(req: ResolveDetailRequest):
    """Resolve one enabled source by known URL or code, then fetch/cache detail."""
    from scrapers import SOURCE_MODULES, DETAIL_FALLBACK_MODULES, search_source_status
    source = (req.source or "").strip().lower()
    code = (req.code or "").strip()
    config = load_config()
    enabled = [str(s).lower() for s in (config.get("sources") or [])]
    # JAV321 is deliberately not a selectable/list source. It is allowed only
    # through this detail resolver as the final sample-image fallback.
    detail_fallback = source == "jav321"
    known_source = source in SOURCE_MODULES or source in DETAIL_FALLBACK_MODULES
    if not known_source or (source not in enabled and not detail_fallback):
        return {"success": True, "status": "disabled", "detail": None}
    proxy = config.get("proxy") or None
    url = (req.url or "").strip()
    if config.get("javdb_app_enabled") and source in ("javdb", "fc2") and (not req.opened or not url):
        return {"success": True, "status": "disabled", "detail": None}
    try:
        seed = None
        if not url:
            rows, status = await search_source_status(
                code, SEARCH_MODE_CODE, source, proxy=proxy, max_results=3)
            if status != "ok":
                return {"success": True, "status": status, "detail": None}
            wanted = re.sub(r"[^a-z0-9]", "", code.lower())
            seed = next((row for row in rows
                         if re.sub(r"[^a-z0-9]", "", str(row.get("code", "")).lower()) == wanted), None)
            if not seed:
                return {"success": True, "status": "empty", "detail": None}
            url = (seed.get("url") or "").strip()
            if seed.get("detail_loaded"):
                return {"success": True, "status": "ok", "detail": seed, "url": url}
        if not url:
            return {"success": True, "status": "empty", "detail": seed}
        result = await enrich([{"url": url, "source": source, "code": code}], proxy=proxy,
                              concurrency=1, per_timeout=15.0, with_status=True, interactive=req.opened)
        detail, status = result[0] if result else (None, "error")
        return {"success": True, "status": status, "detail": detail, "url": url,
                "javdb_app_status": app_status() if config.get("javdb_app_enabled") else ""}
    except Exception as e:
        return {"success": True, "status": "error", "detail": None,
                "error": f"{type(e).__name__}: {e}"}


@app.get("/api/latest/fc2-seeds")
async def api_fc2_seeds():
    """Independent, direct-only discovery for the App FC2 tab. Never page JavDB here."""
    config = load_config()
    sources = config.get("latest_sources") or config.get("sources", ["javbus", "javdb"])
    if not (config.get("show_latest", True) and config.get("javdb_app_enabled") is True
            and config.get("fc2_latest_use_sukebei", True) and {"fc2", "javdb"}.intersection(sources)):
        return {"success": True, "results": [], "disabled": True}
    rows = await fc2_scraper.latest_seed_page(config.get("proxy") or None)
    return {"success": True, "results": rows}


@app.get("/api/latest")
async def api_latest(source: str = Query(None, description="只抓单个来源（用于首页边抓边显示）"),
                     zone: Optional[str] = None, page: int = 1, seed_numbers: str = ""):
    """
    首页最新片源（未搜索时展示）。来源/数量取自配置。
    - 指定 zone：只取 JavDB App 指定分区的一页，独立 FC2 来源仅支持 fc2 分区。
    - 不带 source：抓取全部启用来源并合并（兼容旧行为）。
    - 带 source：只抓该来源，前端可对各来源并行请求、边到边显示。
    """
    config = load_config()
    if not config.get("show_latest", True):
        return {"success": True, "results": [], "disabled": True}
    proxy = config.get("proxy") or None
    all_sources = config.get("latest_sources") or config.get("sources", ["javbus", "javdb"])
    per_source = int(config.get("latest_per_source", 40))
    limits = config.get("latest_limits") or {}

    if zone is not None or page != 1:
        allowed = (source == "javdb" and zone in ("uncensored", "censored", "fc2")
                   or source == "fc2" and zone == "fc2")
        if not (allowed and source in all_sources and config.get("javdb_app_enabled") is True and page > 0):
            raise HTTPException(status_code=400, detail="请检查 App API、首页来源、分区和页码")
        diagnostics = {}
        rows = await javdb_scraper.fetch_app_latest(zone, APP_PAGE_SIZE, page=page, diagnostics=diagnostics)
        # Seed numbers are local cache hints, never part of the upstream query or its cache key.
        metadata = {}
        if (zone == "fc2" and page > 1 and seed_numbers and config.get("fc2_latest_use_sukebei", True)
                and config.get("fc2_missav_enabled", True)):
            metadata = fc2_scraper.cached_seed_metadata(seed_numbers)
        return {"success": diagnostics.get("app") == "ready", "source": source, "zone": zone,
                "page": page, "results": rows, "total": len(rows), "app": diagnostics.get("app"),
                **({"seed_metadata": metadata} if metadata else {}),
                "has_more": bool(rows and diagnostics.get("has_more"))}

    # 单来源模式：校验来源在启用列表内，只抓这一个（不合并）
    if source:
        if source not in all_sources:
            return {"success": False, "source": source, "results": [],
                    "detail": f"来源 {source} 未启用"}
        sources = [source]
    else:
        sources = all_sources

    try:
        javdb_diagnostics = {} if "javdb" in sources else None
        fc2_diagnostics = {} if "fc2" in sources else None
        options = {"javdb_diagnostics": javdb_diagnostics} if javdb_diagnostics is not None else {}
        if fc2_diagnostics is not None:
            options["fc2_diagnostics"] = fc2_diagnostics
        results = await get_latest(proxy=proxy, sources=sources,
                                   per_source=per_source, limits=limits, **options)
        return {"success": True, "source": source or "", "sources": all_sources,
                "total": len(results), "results": results,
                **({"javdb_latest": javdb_diagnostics} if javdb_diagnostics else {}),
                **({"fc2_latest": fc2_diagnostics} if fc2_diagnostics else {})}
    except Exception as e:
        # 首页最新失败不应阻塞使用，返回空列表 + 错误信息
        return {"success": False, "source": source or "", "results": [], "detail": str(e)}


@app.get("/api/javdb/test")
async def api_javdb_test():
    """
    JavDB 连通诊断（V1.4.2）。
    返回是否可达 / 是否命中 Cloudflare 盾 / 出口 IP 所在国（判断是否需要日本 IP）/ 解析条数。
    """
    config = load_config()
    proxy = config.get("proxy") or None
    try:
        result = await javdb_scraper.diagnose(proxy=proxy)
        return {"success": True, **result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"JavDB 诊断失败: {str(e)}")


@app.get("/api/javdb/app/test")
def api_javdb_app_test():
    return JSONResponse(check_app_api(), headers={"Cache-Control": "no-store"})


@app.get("/api/javdb/app/probe")
def api_javdb_app_probe():
    return JSONResponse(probe_app_api(), headers={"Cache-Control": "no-store"})


@app.post("/api/javdb/app/magnets/{movie_id}")
async def api_javdb_app_magnets(movie_id: str):
    data = await javdb_scraper.load_app_magnets(movie_id) if javdb_scraper.app_enabled() else {"status": "disabled"}
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@app.get("/api/javdb/app/preview/{movie_id}")
def api_javdb_app_preview(movie_id: str):
    result = check_preview(movie_id) if javdb_scraper.app_enabled() else {"status": "disabled"}
    if result["status"] == "available":
        url = start_playback(result["url"], load_config().get("proxy") or None)
        result = {"status": "available", "url": url}
    return JSONResponse(result, status_code=200 if result["status"] == "available" else 404,
                        headers={"Cache-Control": "no-store"})


@app.get("/api/javdb/app/preview-media/{handle}/{name}", include_in_schema=False)
async def api_javdb_preview_media(handle: str, name: str, request: Request):
    return await serve_resource(handle, name, request.headers.get("range", ""))


class JavdbAppLoginRequest(BaseModel):
    username: str
    password: SecretStr
    challenge_id: str = ""
    captcha: SecretStr = SecretStr("")


@app.post("/api/javdb/app/captcha")
def api_javdb_app_captcha():
    return JSONResponse(request_login_challenge(), headers={"Cache-Control": "no-store"})


@app.post("/api/javdb/app/login")
def api_javdb_app_login(req: JavdbAppLoginRequest):
    result = login_and_test(req.username, req.password.get_secret_value(), req.challenge_id, req.captcha.get_secret_value())
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@app.delete("/api/javdb/app/session")
def api_javdb_app_logout():
    return JSONResponse(clear_session(), headers={"Cache-Control": "no-store"})


@app.get("/api/fc2/test")
async def api_fc2_test():
    """
    FC2（fc2ppvdb.com）连通诊断（V1.4.3）。
    fc2ppvdb 强制 Cloudflare Turnstile，必须走 FlareSolverr；
    返回是否可达 / 是否命中盾 / 取页方式 / 解析条数。
    """
    config = load_config()
    proxy = config.get("proxy") or None
    try:
        result = await fc2_scraper.diagnose(proxy=proxy)
        return {"success": True, **result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"FC2 诊断失败: {str(e)}")


@app.post("/api/resources/search")
@app.post("/api/jackett/search")  # 旧前端/API 兼容
async def api_jackett_search(req: JackettSearchRequest):
    """
    资源搜索（磁力/种子）。
      - 默认数据源：sukebei.nyaa.si（直连、磁力齐全），无需任何配置即可用。
      - jackett_enabled 开启且已配置 Jackett 时：Jackett 优先；Jackett 无结果/失败再用 sukebei 兜底。
    """
    if not req.query or not req.query.strip():
        raise HTTPException(status_code=400, detail="搜索词不能为空")

    config = load_config()
    query = req.query.strip()
    proxy = config.get("proxy") or None
    jackett_enabled = bool(config.get("jackett_enabled", False))
    jackett_url = config.get("jackett_url", "").strip()
    api_key = config.get("jackett_api_key", "").strip()

    results, source = [], "sukebei"
    try:
        if jackett_enabled and jackett_url and api_key:
            indexers = req.indexers or config.get("jackett_indexers", "all") or "all"
            timeout = int(config.get("jackett_timeout", 20))
            try:
                results = await search_jackett(
                    query=query, jackett_url=jackett_url, api_key=api_key,
                    indexers=indexers, proxy=None, timeout=timeout,
                )
                source = "jackett"
            except Exception as e:
                print(f"[资源搜索] Jackett 失败，回退 sukebei: {e!r}")
                results = []
            if not results:
                results = await search_sukebei(query, proxy=proxy)
                source = "sukebei(Jackett兜底)"
        else:
            results = await search_sukebei(query, proxy=proxy)
            source = "sukebei"
        return {"success": True, "total": len(results), "results": results,
                "source": source, "source_url": "https://sukebei.nyaa.si/"
                if source.startswith("sukebei") else jackett_url,
                "jackett_optional": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"资源搜索失败: {str(e)}")


@app.get("/api/jackett/status")
async def api_jackett_status():
    """检测 Jackett 是否可用（轻量探活，不触发真实搜索，详见 jackett.check_status）。"""
    config = load_config()
    timeout = int(config.get("jackett_timeout", 15) or 15)
    return await jackett.check_status(
        config.get("jackett_url", "").strip(),
        config.get("jackett_api_key", "").strip(),
        timeout=timeout,
    )


@app.get("/api/jackett/download")
async def api_jackett_download(
    url: str = Query(..., description="原始 .torrent 直链"),
    name: str = Query("download", description="保存文件名（通常用番号）"),
):
    """
    种子直链代理下载。
    Jackett 返回的 .torrent 直链常带其自身地址（如 http://localhost:9117/...），
    外网浏览器点击打不开。改由后端（与 Jackett 同网/同机）取回，再以附件形式
    回传给浏览器，从而在任意网络下都能下载到种子文件。
    """
    if not url or not url.startswith("http"):
        raise HTTPException(status_code=400, detail="无效的种子地址")
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            resp = await client.get(url)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"种子下载失败: {e}")
    if resp.status_code != 200 or not resp.content:
        raise HTTPException(status_code=502, detail=f"种子下载失败 HTTP {resp.status_code}")

    safe = re.sub(r'[^\w.\-]', '_', name).strip("_") or "download"
    if not safe.lower().endswith(".torrent"):
        safe += ".torrent"
    return Response(
        content=resp.content,
        media_type="application/x-bittorrent",
        headers={"Content-Disposition": f'attachment; filename="{safe}"'},
    )


@app.post("/api/translate")
async def api_translate(req: TranslateRequest):
    config = load_config()
    try:
        result = await translate(
            text=req.text,
            provider=req.provider,
            config=config,
            from_lang=req.from_lang,
            to_lang=req.to_lang,
        )
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _translation_preview_config(req: TranslationSettingsRequest) -> dict:
    config = load_config()
    provider = req.provider
    saved = translation_provider_config(config, provider)
    settings = dict(req.settings)
    for key in TRANSLATION_SECRET_FIELDS & settings.keys():
        if settings[key].startswith("***"):
            settings[key] = saved.get(key, "")
    return {**config, "translate_provider_configs": {provider: {**saved, **settings}},
            "translate_timeout_seconds": req.timeout_seconds}


@app.post("/api/translate/test")
async def api_test_translation(req: TranslationSettingsRequest):
    return await translate("今日はいい天気ですね。", req.provider, _translation_preview_config(req))


@app.post("/api/translate/models")
async def api_translation_models(req: TranslationSettingsRequest):
    return await translation_models(req.provider, _translation_preview_config(req))


@app.get("/api/config")
async def api_get_config():
    config = load_config()
    # 脱敏返回（隐藏密钥）
    safe_config = dict(config)
    safe_config["javdb_app_session_saved"] = load_session() is not None
    safe_config["javdb_app_status"] = app_status()
    safe_config["fc2_latest_caps"] = {"legacy": fc2_scraper.FC2_LATEST_MAX, "app": fc2_scraper.FC2_APP_LATEST_MAX}
    for key in ["baidu_secret_key", "aliyun_access_key_secret", "jackett_api_key", "qb_password", "tr_password", "javdb_cookie", "fc2_cookie", "dmm_api_id", "dmm_affiliate_id", "emby_api_key"]:
        if safe_config.get(key):
            v = safe_config[key]
            safe_config[key] = "***" + v[-4:] if len(v) > 4 else "****"
    # 新翻译配置是嵌套结构，所有常见密钥字段都必须递归脱敏。
    def mask_nested(value):
        if not isinstance(value, dict):
            return value
        masked = {}
        for key, item in value.items():
            if key in TRANSLATION_SECRET_FIELDS and isinstance(item, str) and item:
                masked[key] = "***" + item[-4:] if len(item) > 4 else "****"
            else:
                masked[key] = mask_nested(item)
        return masked
    nested = config.get("translate_provider_configs") or {}
    visible_settings = {}
    for provider, settings in nested.items():
        if isinstance(settings, dict):
            effective = translation_provider_config(config, provider)
            settings = {**settings, **{field: effective[field] for field in ("model", "base_url") if field in settings}}
        visible_settings[provider] = settings
    safe_config["translate_provider_configs"] = mask_nested(visible_settings)
    # 禁止缓存，确保保存后立即读到最新设置
    return JSONResponse(content=safe_config, headers={"Cache-Control": "no-store"})


@app.post("/api/config")
async def api_set_config(req: ConfigUpdateRequest, refresh_monitor: bool = True):
    config = load_config()

    update = req.dict(exclude_none=True)
    # 如果是脱敏值则不更新
    for key in ["baidu_secret_key", "aliyun_access_key_secret", "jackett_api_key", "qb_password", "tr_password", "javdb_cookie", "fc2_cookie", "dmm_api_id", "dmm_affiliate_id", "emby_api_key"]:
        v = update.get(key, "")
        if v and v.startswith("***"):
            update.pop(key, None)

    # 嵌套密钥若仍是脱敏占位符，则从原配置恢复；非密钥字段正常更新。
    if isinstance(update.get("translate_provider_configs"), dict):
        for provider, settings in update["translate_provider_configs"].items():
            if not isinstance(settings, dict):
                continue
            saved = translation_provider_config(config, provider)
            for key in TRANSLATION_SECRET_FIELDS & settings.keys():
                if isinstance(settings[key], str) and settings[key].startswith("***"):
                    settings[key] = saved.get(key, "")

    config.update(update)
    try:
        library._directory_configs(config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    ok = save_config(config)
    # 配置变更后同步日志详略
    try:
        logbus.set_verbose(config.get("log_verbose", True))
    except Exception:
        pass
    # 按总开关刷新后台监控；手动扫描可延后刷新，避免抢占扫描锁。
    try:
        if ok and refresh_monitor:
            library.ensure_monitor()
    except Exception as e:
        print(f"[config] 刷新刮削监控失败: {e}")
    return {"success": ok}


# ──────────────────────────────────────────────
# 下载器（V1.4 qBittorrent / V1.5 + Transmission，经 downloader 抽象层调度）
# ──────────────────────────────────────────────

class QbAddRequest(BaseModel):
    download_url: str                  # 磁力链或 .torrent 链接
    save_path: Optional[str] = None    # 覆盖默认保存目录
    category: Optional[str] = None     # 覆盖默认分类
    code: Optional[str] = None         # 该影片番号（来自搜索结果，用于刮削时精确识别）
    title: Optional[str] = None        # 该影片标题（辅助匹配）
    meta: Optional[dict] = None        # 该影片列表/详情里已呈现的完整元数据，供下载完成后直接刮削


@app.get("/api/trackers")
async def api_get_trackers():
    state = await qbittorrent.ensure_trackers_fresh(load_config())
    labels = {"remote": "在线 best 列表", "file": "本地缓存",
              "user": "用户自定义", "fallback": "内置兜底"}
    return {"ok": True, "count": len(state["list"]), "source": state["source"],
            "source_label": labels.get(state["source"], state["source"]),
            "trackers": state["list"]}


@app.post("/api/trackers/refresh")
async def api_refresh_trackers():
    return await qbittorrent.refresh_trackers(load_config())


@app.post("/api/qbittorrent/add")
async def api_qb_add(req: QbAddRequest):
    """把磁力链/种子推送到当前下载器（qB 或 Transmission，由 downloader_type 决定）。"""
    config = load_config()
    if not downloader.is_configured(config):
        raise HTTPException(status_code=400,
                            detail=f"未配置下载器（{downloader.active_type(config)}）地址，请在设置中填写")
    print(f"[推送→{downloader.active_type(config)}] 保存目录="
          f"{(req.save_path if req.save_path is not None else downloader.default_save_path(config)) or '默认'}  "
          f"分类={(req.category if req.category is not None else downloader.default_category(config)) or '无'}  "
          f"链接={req.download_url[:60]}", flush=True)
    magnet_limit = int(config.get("magnet_upload_limit_kbps", 0) or 0)
    if magnet_limit > 0:
        print(f"[推送] 单种上传限速={magnet_limit} KB/s", flush=True)
    result = await downloader.add_torrent(
        config,
        download_url=req.download_url,
        save_path=req.save_path,
        category=req.category,
        upload_limit_kbps=magnet_limit,
    )
    if not result.get("success"):
        print(f"[推送] 失败：{result.get('error', '')}", flush=True)
        raise HTTPException(status_code=502, detail=result.get("error", "推送失败"))
    print("[推送] 成功", flush=True)

    # 记下「列表里已呈现的元数据」，供下载完成后刮削直接使用（不再从文件名重识别番号+重刮削，
    #   修纯数字番号识别出错）；磁力链且开了「下完即删」则标记，由后台轮询下完后删种(保留文件)。
    is_magnet = (req.download_url or "").lower().startswith("magnet:")
    meta = dict(req.meta) if isinstance(req.meta, dict) else {}
    if req.code and not meta.get("code"):
        meta["code"] = req.code
    if req.title and not meta.get("title"):
        meta["title"] = req.title
    ih = (result.get("hash") or "").lower()
    if ih:
        autodel = is_magnet and bool(config.get("magnet_delete_completed", False))
        try:
            intake.register(ih, meta, autodelete=autodel)
            if autodel:
                print(f"[推送] 已标记下完即删（保留文件）hash={ih[:12]}", flush=True)
        except Exception as e:
            print(f"[推送] 记录入库元数据失败：{e}", flush=True)
    return result


@app.get("/api/qbittorrent/status")
async def api_qb_status():
    """检测当前下载器连通性（保留旧路径，前端兼容）。"""
    config = load_config()
    return await downloader.get_status(config)


@app.get("/api/downloader/status")
async def api_downloader_status():
    """检测当前下载器连通性（通用路径，返回含 type 字段）。"""
    config = load_config()
    return await downloader.get_status(config)


# ──────────────────────────────────────────────
# 前端静态文件服务
# ──────────────────────────────────────────────

FRONTEND_DIR = Path(__file__).parent.parent / "frontend"

if FRONTEND_DIR.exists():
    @app.get("/assets/hls-light-1.7.5.min.js", include_in_schema=False)
    async def serve_hls_player():
        return FileResponse(FRONTEND_DIR / "vendor" / "hls-light-1.7.5.min.js",
                            media_type="application/javascript",
                            headers={"Cache-Control": "public, max-age=31536000, immutable"})

    @app.get("/", response_class=HTMLResponse)
    async def serve_index():
        index = FRONTEND_DIR / "index.html"
        if index.exists():
            return HTMLResponse(content=index.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>Frontend not found</h1>", status_code=404)

    @app.get("/login", response_class=HTMLResponse)
    async def serve_login():
        login = FRONTEND_DIR / "login.html"
        if login.exists():
            return HTMLResponse(content=login.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>Login page not found</h1>", status_code=404)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8085")),
        reload=False,
        log_level="info",
    )
