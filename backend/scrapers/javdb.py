"""
JavDB 刮削器（V1.4.2 — 重点优化）

相对 1.4.1 的改进：
  1. 反爬增强：自动携带 over18 / locale / theme 等 Cookie，补全更像浏览器的请求头，
     失败自动重试，从根上解决「Cloudflare 拦截 / 年龄门 → 列表 0 条」的问题。
  2. 可选 FlareSolverr：配置了 javdb_flaresolverr_url 时，所有 JavDB 请求改走
     FlareSolverr 拿到过盾后的 HTML，适合服务器自建 CF 突破服务。
  3. 连通诊断 diagnose()：返回 HTTP 状态 / 是否命中 CF 盾 / 出口 IP 所在国 / 解析条数，
     用于判断「是否需要日本 IP 才能访问」。
  4. 详情抓取扩充：磁力链、样品图、评分人数、演员、片商/发行/系列等字段更完整，
     供合并时补全其它来源缺失的信息。

JavDB 特有信息（磁力链 magnets / 样品图 samples / 评分人数 score_count）
仅在 fetch_detail 详情抓取阶段返回，列表页保持轻量。
"""
import re
import asyncio
from contextlib import AsyncExitStack
from itertools import zip_longest
from time import monotonic
from typing import Optional
from urllib.parse import urlsplit
import httpx
from bs4 import BeautifulSoup

import javdb_app
from ._fsgate import (flaresolverr_request as _fs_request, fs_candidates as _fs_candidates,
                      normalize_fs_url as _normalize_fs_url, resolved_endpoint as _fs_resolved,
                      discover_auto as _fs_discover,
                      PRIO_DETAIL, PRIO_SEARCH, PRIO_LATEST)

JAVDB_BASE = "https://javdb.com"
SOURCE = "JavDB"
_MIXED_ZONE_TIMEOUT = 35.0  # Each zone must finish before the combined source timeout.
_APP_IMAGE_PATH = re.compile(
    r"/[a-zA-Z0-9_-]+/(covers|small_covers|samples)/([a-zA-Z0-9]{2}/[a-zA-Z0-9_-]+\.(?:jpg|jpeg|png|webp))"
)
_LTX_MAGNET_NAME = re.compile(r"(?<![a-zA-Z0-9])LTX(?![a-zA-Z0-9])", re.IGNORECASE)

# 模拟桌面 Chrome 的完整请求头，降低被 WAF 识别为脚本的概率
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8,en;q=0.7",
    "Referer": "https://javdb.com/",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

# 绕过年龄确认门 + 锁定中文界面（界面语言影响详情字段中文标签匹配）
BASE_COOKIES = {
    "over18": "1",
    "locale": "zh",
    "theme": "auto",
}


def _abs(href: str) -> str:
    if not href:
        return ""
    if href.startswith("//"):
        return "https:" + href
    if href.startswith("http"):
        return href
    return JAVDB_BASE + href


def _looks_like_image(u: str) -> bool:
    """粗判一个 URL 是否指向图片（用于确认灯箱 href 是大图而非跳转链接）。"""
    u = (u or "").lower()
    return bool(re.search(r"\.(jpe?g|png|webp)(\?|#|$)", u)) or "jdbstatic" in u


def _hi_res_cover(url: str) -> str:
    """
    JavDB 缩略图 → 高清大封面：确定性 URL 升级，零额外网络请求。

    列表/部分详情给的是缩略图，与高清大封面 URL 仅路径段不同、文件名(hash)完全相同：
      https://c0.jdbstatic.com/thumbs/yw/YwGVre.jpg
      → https://c0.jdbstatic.com/covers/yw/YwGVre.jpg
    无 /thumbs/ 段的 URL 原样返回（已是大图或无法识别，前端仍以缩略图兜底，不会变差）。
    """
    if not url:
        return url
    return re.sub(r"/thumbs/", "/covers/", url, count=1)


def _pick_detail_cover(soup) -> str:
    """
    取详情页 DVD 完整高清大封面。

    JavDB 改版后，详情页主封面 <img> 的 src 往往是低清缩略占位（懒加载），
    真正的高清原图在「点击放大」的灯箱链接(a 的 href)上。因此：
      ① 优先取灯箱原图 href（a.video-cover / 封面容器内的 a / data-fancybox）；
      ② 退回 <img> 的 data-src（懒加载真图）；
      ③ 最后才用 <img> 的 src（可能是缩略占位，保底不空）。
    """
    cover = ""
    cover_link = (soup.select_one("a.video-cover[href]")
                  or soup.select_one("div.column-video-cover a[href]")
                  or soup.select_one("a[data-fancybox][href]"))
    if cover_link:
        href = cover_link.get("href") or ""
        if _looks_like_image(href):
            cover = href
    if not cover:
        cover_tag = (soup.select_one("div.column-video-cover img")
                     or soup.select_one("img.video-cover"))
        if cover_tag:
            cover = cover_tag.get("data-src") or cover_tag.get("src") or ""
    if cover.startswith("//"):
        cover = "https:" + cover
    # 无论抓到的是 covers 大图还是 thumbs 缩略图，统一升级为高清大封面
    return _hi_res_cover(cover)


# ──────────────────────────────────────────────
# JavDB 运行时配置（FlareSolverr / 手动 Cookie）
# 由 config_manager 懒加载，避免改动聚合器与上层签名
# ──────────────────────────────────────────────
def _runtime_options() -> dict:
    """读取 JavDB 专属运行配置：FlareSolverr 地址、手动 cf_clearance Cookie 等。"""
    try:
        from config_manager import load as load_config
        cfg = load_config()
        return {
            "flaresolverr_url": (cfg.get("javdb_flaresolverr_url") or "").strip(),
            "cookie": (cfg.get("javdb_cookie") or "").strip(),
            "app_api_enabled": cfg.get("javdb_app_enabled") is True,
            "latest_mixed": cfg.get("javdb_latest_mixed") is True,
            # FlareSolverr 是否复用主代理（默认是）。某些部署 FlareSolverr 自带出口，应关掉走直连。
            "flaresolverr_use_proxy": cfg.get("javdb_flaresolverr_use_proxy", True),
        }
    except Exception:
        return {"flaresolverr_url": "", "cookie": "", "flaresolverr_use_proxy": True}


def app_enabled() -> bool:
    return bool(_runtime_options().get("app_api_enabled"))


def _app_text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _app_code_key(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", code.upper())


def _app_image(value) -> str:
    url = _app_text(value)
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return ""
    if parts.scheme != "https" or parts.netloc.lower() != host:
        return ""
    if host.endswith((".jdbstatic.com", ".javdb.com")):
        return url
    if host == "tp.mllsh.com" and (path := _APP_IMAGE_PATH.fullmatch(parts.path)):
        folder, filename = path.groups()
        public_folder = "thumbs" if folder == "small_covers" else folder
        return f"https://c0.jdbstatic.com/{public_folder}/{filename}"
    return ""


def _app_row(movie: dict, zone: str = "") -> Optional[dict]:
    movie_id = _app_text(movie.get("id"))
    code = _app_text(movie.get("number"))
    title = _app_text(movie.get("title")) or _app_text(movie.get("origin_title"))
    cover = _app_image(movie.get("cover_url"))
    thumb = _app_image(movie.get("thumb_url"))
    if not re.fullmatch(r"[a-zA-Z0-9]{1,32}", movie_id) or not code or not title:
        return None
    fc2_num = javdb_app.fc2_number(code)
    if fc2_num:
        code = f"FC2-PPV-{fc2_num}"
    elif zone == "fc2":
        return None
    crack_model = movie.get("crack_model")
    row = {
        "source": SOURCE, "url": f"{JAVDB_BASE}/v/{movie_id}", "code": code, "title": title,
        "cover": cover or (_hi_res_cover(thumb) if thumb else ""), "cover_thumb": thumb,
        "release_date": _app_text(movie.get("release_date")),
        "javdb_updated_at": _app_text(movie.get("updated_at"))[:10],
        "javdb_zone": zone or javdb_app.movie_zone(movie),
        "javdb_preview_id": movie_id if movie.get("has_preview_video") is True else "",
        "javdb_preview_status": "available" if movie.get("has_preview_video") is True else "",
        "javdb_ltx_playable": (movie.get("can_play") is True and isinstance(crack_model, dict)
                               and _app_text(crack_model.get("key")).lower() == "ltx"),
        "has_magnet": str(movie.get("magnets_count", "")).isdigit() and int(movie["magnets_count"]) > 0,
        "detail_loaded": False,
    }
    if fc2_num:
        row["sources"] = ["FC2", SOURCE]
    return row


def app_cache_key(session: javdb_app.Session, url: str) -> str:
    match = re.fullmatch(r"https?://(?:www\.)?javdb\.com/v/([a-zA-Z0-9]+)(?:[?#].*)?", url)
    if match:
        url = f"{JAVDB_BASE}/v/{match.group(1)}"
    return f"javdb-app:v3:{session.cache_key}:{url}"


async def load_app_magnets(movie_id: str) -> dict:
    """Only continue a validated App detail, never initiate a lookup from a list ID."""
    from . import _detailcache
    if not re.fullmatch(r"[a-zA-Z0-9]{1,32}", movie_id):
        return {"status": "invalid"}
    session = javdb_app.load_session()
    if not session:
        return {"status": "login_required"}
    url = f"{JAVDB_BASE}/v/{movie_id}"
    key = app_cache_key(session, url)
    detail = _detailcache.get(key)
    if not detail or detail.get("url") != url or not detail.get("detail_loaded"):
        return {"status": "detail_required"}
    if not detail.get("javdb_magnets_pending"):
        return {"status": "ok", "magnets": detail.get("magnets", [])}
    result = await asyncio.to_thread(javdb_app.fetch_magnets, session, movie_id)
    status = result.get("status")
    items = result.get("magnets")
    if status != "ok":
        return {"status": "session_expired" if status == "auth_required" else status or "unavailable"}
    if not isinstance(items, list):
        return {"status": "unavailable"}
    resources = app_magnets(items, detail["code"])
    if items and not resources:
        return {"status": "unavailable"}
    _detailcache.put(key, {**detail, "javdb_magnets_pending": False, "magnets": resources,
                           "has_magnet": bool(resources), "has_ltx_magnet": any(r["is_ltx"] for r in resources)})
    return {"status": "ok", "magnets": resources}


def app_magnets(magnets: list, code: str = "JavDB") -> list[dict]:
    resources = []
    for item in magnets:
        info_hash = _app_text(item.get("hash")) if isinstance(item, dict) else ""
        if not re.fullmatch(r"(?:[a-fA-F0-9]{40}|[A-Z2-7]{32})", info_hash):
            continue
        size = item.get("size")
        name = _app_text(item.get("name")) or _app_text(item.get("title"))
        resources.append({
            "name": name or code,
            "link": f"magnet:?xt=urn:btih:{info_hash}",
            "size": f"{size} MB" if type(size) in (int, float) else _app_text(size),
            "date": _app_text(item.get("created_at"))[:10],
            "hd": item.get("hd") in (True, 1, "true", "1"),
            "subtitle": item.get("cnsub") in (True, 1, "true", "1"),
            "is_ltx": bool(_LTX_MAGNET_NAME.search(name)),
        })
    return resources


async def fetch_app_detail(url: str, session: javdb_app.Session) -> Optional[dict]:
    match = re.fullmatch(r"https?://(?:www\.)?javdb\.com/v/([a-zA-Z0-9]+)(?:[?#].*)?", url)
    if not match:
        return None
    movie_id = match.group(1)
    movie = await asyncio.to_thread(javdb_app.fetch_detail, session, movie_id)
    row = _app_row(movie)
    if not row or movie.get("id") != movie_id:
        return None

    actors = movie.get("actors")
    tags = movie.get("tags")
    magnets = movie.get("magnets") or []
    if not isinstance(magnets, list) or any(value is not None and not isinstance(value, list) for value in (actors, tags)):
        return None
    preview_images = movie.get("preview_images")
    if preview_images is not None and not isinstance(preview_images, list):
        return None
    samples = [
        _app_image(item.get("large_url")) or _app_image(item.get("thumb_url"))
        for item in (preview_images or []) if isinstance(item, dict)
    ]
    samples = list(dict.fromkeys(url for url in samples if url))[:30]

    resources = app_magnets(magnets, row["code"])
    duration = movie.get("duration")
    preview_url = movie.get("preview_video_url")
    if javdb_app.valid_preview_url(preview_url):
        row["javdb_preview_id"] = movie_id
        row["javdb_preview_status"] = "available"
    elif row["javdb_preview_status"] != "available":
        row["javdb_preview_status"] = "unavailable" if preview_url else "missing"
    actor_rows = [{"name": _app_text(item.get("name")), "avatar": _app_image(item.get("avatar_url"))}
                  for item in (actors or []) if isinstance(item, dict) and _app_text(item.get("name"))]
    row.update({
        "duration": f"{duration} 分钟" if type(duration) is int and duration > 0 else _app_text(duration),
        "director": _app_text(movie.get("director_name")),
        "studio": _app_text(movie.get("maker_name")),
        "label": _app_text(movie.get("label_name")) or _app_text(movie.get("publisher_name")),
        "series": _app_text(movie.get("series_name")),
        "score": str(movie["score"]) if type(movie.get("score")) in (int, float) else _app_text(movie.get("score")),
        "actors": actor_rows,
        "tags": [name for item in (tags or [])
                 if (name := _app_text(item.get("name") if isinstance(item, dict) else item))],
        "samples": samples,
        "magnets": resources,
        "has_magnet": row["has_magnet"] or bool(resources),
        "javdb_magnets_pending": not resources and str(movie.get("magnets_count")) != "0",
        "has_ltx_magnet": any(item["is_ltx"] for item in resources),
        "description": next((_app_text(movie.get(key)) for key in ("description", "summary", "synopsis")
                             if _app_text(movie.get(key))), ""),
        "detail_loaded": True,
    })
    return row



def _merge_cookies(extra_cookie: str = "") -> dict:
    """合并基础 Cookie 与用户手动填入的 Cookie 字符串（如 cf_clearance=xxx; ...）。"""
    cookies = dict(BASE_COOKIES)
    if extra_cookie:
        for part in extra_cookie.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                k, v = k.strip(), v.strip()
                if k:
                    cookies[k] = v
    return cookies


def _flaresolverr_cookies() -> dict:
    """只向 FlareSolverr 传递无会话状态的站点偏好 Cookie。

    浏览器导出的 cf_clearance 与生成它的浏览器指纹、User-Agent 和出口 IP 绑定，
    交给 FlareSolverr 的独立 Chromium 会话通常无效，反而会让挑战持续失败。
    _jdb_session 等登录 Cookie 也不应进入 FlareSolverr 的请求日志。
    """
    return dict(BASE_COOKIES)


def _is_cf_challenge(html: str, status: int = 200) -> bool:
    """
    判断返回内容是否为 Cloudflare 验证页 / 拦截页（而非真正的 JavDB 页面）。
    注意：空内容不再一律当作 CF——空内容可能是代理/上游 5xx 错误，
    交由上层按 status 区分，避免把代理故障误报成「CF 盾」。
    """
    if status in (403, 429, 503):
        return True
    if not html:
        return False
    head = html[:8000].lower()
    markers = (
        "just a moment",
        "cf-browser-verification",
        "challenge-platform",
        "cf-chl",
        "checking your browser",
        "attention required",
        "enable javascript and cookies to continue",
    )
    return any(m in head for m in markers)


# ──────────────────────────────────────────────
# 统一取页层：FlareSolverr 优先，否则增强 httpx + 重试
# 返回 (html, status, error)
# ──────────────────────────────────────────────
async def _fetch_via_flaresolverr(url: str, flaresolverr_url: str, proxy: Optional[str],
                                  cookies: Optional[dict] = None,
                                  priority: int = PRIO_LATEST) -> tuple[str, int, str]:
    """
    通过 FlareSolverr 获取过盾后的 HTML（统一走 _fsgate 的智能适配 + 全局串行）。
    cookies 用于传入 over18 等绕过年龄门；地址智能适配 / 候选回退 / 缓存 / 串行均由共享层处理。
    priority 透传给闸：详情点击高优先级，可插到首页最新/搜索的批量任务前面。
    """
    return await _fs_request(url, flaresolverr_url, proxy, cookies,
                             max_timeout=40000, read_timeout=70.0, priority=priority)


def _direct_client(proxy: Optional[str], cookies: dict) -> httpx.AsyncClient:
    return httpx.AsyncClient(headers=HEADERS, cookies=cookies, proxy=proxy or None,
                             timeout=20, follow_redirects=True)


async def _fetch_html(url: str, proxy: Optional[str], opts: Optional[dict] = None,
                      retries: int = 2, priority: int = PRIO_LATEST,
                      direct_client: Optional[httpx.AsyncClient] = None) -> tuple[str, int, str]:
    """
    取单页 HTML。优先 FlareSolverr，其次增强 httpx（带 Cookie/请求头/重试）。
    返回 (html, status_code, error_msg)。命中 CF 盾时 error_msg 标记 'cf_challenge'。
    """
    opts = opts or _runtime_options()
    cookies = _merge_cookies(opts.get("cookie", ""))
    flaresolverr = opts.get("flaresolverr_url", "")
    # 设置页留空 → 自动探测本机/同宿主机的 FlareSolverr（带缓存/负缓存，探不到则回退直连）
    if not flaresolverr and direct_client is None:
        flaresolverr = await _fs_discover()
    if flaresolverr:
        # FlareSolverr 用的代理：默认复用主代理；关掉则让其走自身网络出口（直连）
        fs_proxy = proxy if opts.get("flaresolverr_use_proxy", True) else None
        # 手工 Cookie 仍供 httpx 直连使用；FlareSolverr 必须自行取得与自身浏览器
        # 指纹和出口 IP 匹配的 clearance，避免导入不匹配的浏览器会话。
        fs_cookies = _flaresolverr_cookies()
        html, status, err = await _fetch_via_flaresolverr(url, flaresolverr, fs_proxy,
                                                          fs_cookies, priority)
        # 带 Cookie 报错时，自动重试一次不带 Cookie：
        # 某些 FlareSolverr 版本对 cookies 字段敏感会直接 500，去掉 Cookie 往往就能过盾
        # （代价是可能停在年龄门，但至少能拿到页面、由上层识别）。
        # 仅在「确实连上了」FlareSolverr 却报错时重试（err 形如 'flaresolverr: ...'）；
        # 连不上（'flaresolverr 异常: ConnectTimeout' 等）再探一轮也是白费，跳过。
        if err and fs_cookies and "flaresolverr:" in err:
            html2, status2, err2 = await _fetch_via_flaresolverr(url, flaresolverr, fs_proxy,
                                                                 None, priority)
            if not err2:
                html, status, err = html2, status2, ""
        if err:
            return html, status, err
        # 上游/代理返回 4xx/5xx：区分 CF 盾与普通错误
        if status and status >= 400:
            if status in (403, 429, 503) or _is_cf_challenge(html, status):
                return html, status, "cf_challenge"
            return html, status, f"HTTP {status}"
        if _is_cf_challenge(html, status):
            return html, status or 200, "cf_challenge"
        return html, status or 200, ""

    last_err = ""
    last_status = 0
    for attempt in range(retries + 1):
        try:
            if direct_client is None:
                async with _direct_client(proxy, cookies) as client:
                    resp = await client.get(url)
            else:
                resp = await direct_client.get(url)
            last_status = resp.status_code
            if resp.status_code != 200:
                last_err = f"HTTP {resp.status_code}"
                # 4xx/5xx 大多是被盾，短暂退避后再试
                await asyncio.sleep(0.6 * (attempt + 1))
                continue
            if _is_cf_challenge(resp.text, resp.status_code):
                last_err = "cf_challenge"
                await asyncio.sleep(0.6 * (attempt + 1))
                continue
            return resp.text, resp.status_code, ""
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            await asyncio.sleep(0.6 * (attempt + 1))
    return "", last_status, last_err


# ──────────────────────────────────────────────
# 列表页解析（卡片级）
# ──────────────────────────────────────────────
def _parse_list(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    items = []
    seen_urls = set()
    for item in soup.select("div.item, a.box[href*='/v/']"):
        a = item if item.name == "a" else item.select_one("a[href]")
        if not a:
            continue
        url = _abs(a.get("href", ""))
        if "/v/" not in url or url in seen_urls:
            continue
        seen_urls.add(url)

        cover = ""
        cover_thumb = ""
        img = item.select_one("div.cover img") or item.select_one("img")
        if img:
            cover = img.get("data-src") or img.get("src") or ""
            if cover.startswith("//"):
                cover = "https:" + cover
            # 列表给的是 thumbs 缩略图：确定性升级为 covers 高清大封面，首页即清晰；
            # 同时保留原缩略图作前端兜底（大封面偶发 404 时回退，不会变差）。
            hi = _hi_res_cover(cover)
            if hi != cover:
                cover_thumb = cover
                cover = hi

        code = ""
        title = ""
        title_tag = item.select_one("div.video-title")
        if title_tag:
            strong = title_tag.find("strong")
            if strong:
                code = strong.get_text(strip=True)
                title = title_tag.get_text(" ", strip=True).replace(code, "", 1).strip()
            else:
                title = title_tag.get_text(strip=True)

        score = ""
        score_count = ""
        score_tag = item.select_one("div.score .value") or item.select_one("div.score")
        if score_tag:
            score_text = score_tag.get_text(strip=True)
            m = re.search(r"([\d.]+)\s*分", score_text) or re.search(r"([\d.]+)", score_text)
            if m:
                score = m.group(1)
            mc = re.search(r"([\d,]+)\s*人", score_text)
            if mc:
                score_count = mc.group(1).replace(",", "")

        release_date = ""
        meta = item.select_one("div.meta")
        if meta:
            release_date = meta.get_text(strip=True)

        # 列表页角标：是否带磁力（JavDB 用绿色 tag 标记）
        has_magnet = bool(item.select_one("span.tag.is-success, .tags .is-success"))

        items.append({
            "code": code,
            "title": title or code,
            "cover": cover,
            "cover_thumb": cover_thumb,   # 大封面 404 时前端回退用的缩略图（无则空）
            "url": url,
            "source": SOURCE,
            "release_date": release_date,
            "duration": "",
            "director": "",
            "studio": "",
            "label": "",
            "series": "",
            "score": score,
            "score_count": score_count,
            "has_magnet": has_magnet,
            "actors": [],
            "tags": [],
            "samples": [],
            "magnets": [],
            "description": "",
            "detail_loaded": False,
        })
    return items


async def _fetch_list_only(list_url_builder, proxy, max_results, max_pages=20,
                           priority=PRIO_LATEST, with_status=False, reuse_connection=False,
                           deadline=None):
    opts = _runtime_options()
    # 走 FlareSolverr 时每页都很慢（浏览器渲染+过盾），只抓 1 页（约 28-40 条，足够首页/首屏），
    # 避免多页累加超过单源超时被整体丢弃；直连（增强 httpx）则保持原页数上限。
    if opts.get("flaresolverr_url") and deadline is None:
        max_pages = 1
    all_items, seen = [], set()
    result_status = "ok"
    async with AsyncExitStack() as stack:
        fetch_options = {}
        if reuse_connection and not opts.get("flaresolverr_url"):
            opts["flaresolverr_url"] = await _fs_discover()
            if not opts["flaresolverr_url"]:
                cookies = _merge_cookies(opts.get("cookie", ""))
                fetch_options["direct_client"] = await stack.enter_async_context(_direct_client(proxy, cookies))
        for page in range(1, max_pages + 1):
            page_url = list_url_builder(page)
            remaining = deadline - monotonic() if deadline is not None else None
            if remaining is not None and remaining <= 0:
                break
            fetch = _fetch_html(page_url, proxy, opts, priority=priority, **fetch_options)
            try:
                html, status, err = await asyncio.wait_for(fetch, timeout=remaining)
            except asyncio.TimeoutError:
                result_status = "partial" if all_items else "error"
                break
            if err:
                print(f"[JavDB] list page{page} 失败: {err} (HTTP {status}) {page_url}")
                result_status = ("partial" if all_items else
                                 "cf_challenge" if err == "cf_challenge" else "error")
                break
            page_items = _parse_list(html)
            if not page_items:
                page_kind = _inspect_page(html).get("kind") if html else ""
                if page_kind:
                    result_status = "partial" if all_items else page_kind
                elif not html:
                    result_status = "partial" if all_items else "empty_response"
                elif html and re.search(r'href=["\'][^"\']*/v/', html, re.IGNORECASE):
                    result_status = "partial" if all_items else "parse_error"
                break
            added = 0
            for it in page_items:
                key = (it.get("code") or it.get("url")).upper()
                if key in seen:
                    continue
                seen.add(key)
                all_items.append(it)
                added += 1
                if len(all_items) >= max_results:
                    break
            if len(all_items) >= max_results or added < 10:
                break
    result = all_items[:max_results]
    return (result, result_status) if with_status else result


# ──────────────────────────────────────────────
# 列表级搜索
# ──────────────────────────────────────────────
async def search_list(query: str, mode: str, proxy: Optional[str] = None, max_results: int = 300,
                      *, allow_app: bool = False) -> list[dict]:
    rows, _ = await search_list_status(query, mode, proxy, max_results, allow_app=allow_app)
    return rows


async def app_search_rows(query: str, mode: str, max_results: int, page: int | None = None):
    num = javdb_app.fc2_number(query)
    term, zone = (f"FC2-{num}", "fc2") if num else (query, "all")
    if page is None:
        movies = await asyncio.to_thread(javdb_app.fetch_search, term, max_results, zone=zone)
        info = {}
    else:
        movies, info = await asyncio.to_thread(javdb_app.search_page, term, zone, page,
                                               min(max_results, javdb_app.SEARCH_PAGE_SIZE))
    rows = [row for movie in movies if (row := _app_row(movie))]
    if mode == "code":
        normalized = _app_code_key(f"FC2-PPV-{num}" if num else query)
        rows = [row for row in rows if _app_code_key(row["code"]) == normalized]
    return rows, info


async def search_list_status(query: str, mode: str, proxy: Optional[str] = None,
                             max_results: int = 300, *, allow_app: bool = False) -> tuple[list[dict], str]:
    """Return list results and the source status needed by the monitor."""
    use_app = allow_app and app_enabled()
    if mode != "actor" and use_app:
        rows, _ = await app_search_rows(query, mode, max_results)
        return rows, "ok"
    f = "actor" if mode == "actor" else "all"
    search_base = f"{JAVDB_BASE}/search?q={query}&f={f}"
    return await _fetch_list_only(
        lambda page: search_base if page == 1 else f"{search_base}&page={page}",
        proxy, max_results, max_pages=1 if use_app else (2 if mode == "code" else 20),
        priority=PRIO_SEARCH, with_status=True)


# ──────────────────────────────────────────────
# 首页最新片源
# ──────────────────────────────────────────────
async def get_latest(proxy: Optional[str] = None, max_results: int = 40, *, diagnostics: dict | None = None) -> list[dict]:
    if max_results <= 0:
        return []
    prefer_app = app_enabled()
    if prefer_app:
        max_results = min(max_results, javdb_app.APP_PAGE_SIZE)
    mixed = max_results > 1 and _runtime_options().get("latest_mixed")
    zones = ("censored", "uncensored") if mixed else ("censored",)
    per_zone = {zone: {"app": "unavailable" if prefer_app else "disabled"} for zone in zones}

    async def load(zone, limit):
        diagnostic = {"diagnostics": per_zone[zone]} if diagnostics is not None else {}
        return await _latest_for_zone(zone, proxy, limit, prefer_app, **diagnostic)

    if not mixed:
        rows = await load("censored", max_results)
        if diagnostics is not None:
            diagnostics.update(requested=max_results, returned=len(rows), zones=per_zone)
        return rows

    # Split the App budget between the selected zones. Never fill a short page.
    first_page = 0 if prefer_app else min(max_results, 40)
    coded, uncoded = await asyncio.gather(
        asyncio.wait_for(
            load("censored", max(first_page, (max_results + 1) // 2)),
            timeout=_MIXED_ZONE_TIMEOUT,
        ),
        asyncio.wait_for(
            load("uncensored", max(first_page, max_results // 2)),
            timeout=_MIXED_ZONE_TIMEOUT,
        ),
        return_exceptions=True,
    )
    mixed = {}
    for pair in zip_longest(coded if isinstance(coded, list) else [],
                            uncoded if isinstance(uncoded, list) else []):
        for row in pair:
            if row:
                key = _app_code_key(row.get("code", "")) or row["url"]
                mixed.setdefault(key, row)
    rows = list(mixed.values())[:max_results]
    if diagnostics is not None:
        diagnostics.update(requested=max_results, returned=len(rows), zones=per_zone)
    # Preserve the selected App ordering when combining the two zones.
    date_key = "release_date" if prefer_app and javdb_app.latest_sort() == "release" else "javdb_updated_at"
    if rows and all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", row.get(date_key) or "") for row in rows):
        rows.sort(key=lambda row: row[date_key], reverse=True)
    return rows


async def _latest_for_zone(zone: str, proxy: Optional[str], max_results: int,
                           prefer_app: bool, *, diagnostics: dict | None = None) -> list[dict]:
    app_args = {"diagnostics": diagnostics} if diagnostics is not None else {}
    if prefer_app:
        return await fetch_app_latest(zone, max_results, **app_args)
    pages = max(3, min(max_results // 28 + 2, 8))
    deadline = monotonic() + (_MIXED_ZONE_TIMEOUT - javdb_app.LATEST_APP_TIMEOUT - 2)
    if diagnostics is not None:
        diagnostics["web"] = True

    def build(page):
        return f"{JAVDB_BASE}/{zone}?sort_type=0" + ("" if page == 1 else f"&page={page}")
    items = await _fetch_list_only(build, proxy, max_results, max_pages=pages,
                                   priority=PRIO_LATEST, reuse_connection=True, deadline=deadline)
    if items:
        for item in items:
            item["javdb_zone"] = zone
    elif zone == "censored":
        # 常规首页仍可作为有码列表失败时的最后回退，分区由条目本身决定。
        items = await _fetch_list_only(
            lambda p: JAVDB_BASE + ("" if p == 1 else f"/?page={p}"),
            proxy, max_results, max_pages=pages, priority=PRIO_LATEST, reuse_connection=True, deadline=deadline)
    return items


async def fetch_app_latest(zone: str, max_results: int, *, page: int = 1, diagnostics: dict | None = None,
                           timeout: float = javdb_app.LATEST_APP_TIMEOUT) -> list[dict]:
    kwargs = {"diagnostics": diagnostics} if diagnostics is not None else {}
    if page != 1:
        kwargs["page"] = page
    if timeout != javdb_app.LATEST_APP_TIMEOUT:
        kwargs["timeout"] = timeout
    movies = await asyncio.to_thread(javdb_app.fetch_latest, max_results, zone=zone, **kwargs)
    rows = {}
    for movie in movies:
        # Trust the requested zone when the list omits type, but reject explicit mismatches.
        actual = "fc2" if javdb_app.fc2_number(movie.get("number")) else javdb_app.movie_zone(movie)
        if actual and actual != zone:
            continue
        if row := _app_row(movie, zone):
            key = _app_code_key(row["code"]) or row["url"]
            rows.setdefault(key, row)
    return list(rows.values())[:max_results]


async def search_app_fc2(query: str, max_results: int) -> list[dict]:
    movies = await asyncio.to_thread(javdb_app.fetch_search, query, max_results, zone="fc2")
    return [row for movie in movies if (row := _app_row(movie, "fc2"))]


# ──────────────────────────────────────────────
# 详情
# ──────────────────────────────────────────────
async def fetch_detail(url: str, proxy: Optional[str] = None) -> Optional[dict]:
    # 详情为用户交互请求 → 高优先级，可插到首页最新/搜索的批量任务前面
    html, status, err = await _fetch_html(url, proxy, _runtime_options(), priority=PRIO_DETAIL)
    if err or not html:
        print(f"[JavDB] detail 失败 {url}: {err} (HTTP {status})")
        return None
    return _parse_detail(html, url)


def _parse_detail(html: str, url: str) -> Optional[dict]:
    soup = BeautifulSoup(html, "html.parser")

    title_tag = soup.select_one("h2.title strong") or soup.select_one("title")
    if not title_tag:
        return None
    title = title_tag.get_text(strip=True)

    cover = _pick_detail_cover(soup)

    info = {
        "title": title, "cover": cover, "url": url, "source": SOURCE,
        "code": "", "release_date": "", "duration": "", "director": "",
        "studio": "", "label": "", "series": "", "score": "", "score_count": "",
        "actors": [], "tags": [], "samples": [], "magnets": [],
        "description": "", "detail_loaded": True,
    }

    panels = soup.select("nav.panel.movie-panel-info .panel-block")
    for panel in panels:
        strong = panel.find("strong")
        if not strong:
            continue
        label = strong.get_text(strip=True)
        value_span = panel.find("span", class_="value")
        if value_span:
            # 多个链接（演员/类别）用「, 」拼接，否则取整段文本
            links = value_span.find_all("a")
            if ("番號" in label or "番号" in label or "ID" in label):
                # The linked prefix and trailing digits can be separate text nodes.
                value = value_span.get_text("", strip=True)
            elif links:
                value = ", ".join(a.get_text(strip=True) for a in links if a.get_text(strip=True))
            else:
                value = value_span.get_text(strip=True)
        else:
            value = panel.get_text(strip=True).replace(label, "").strip(": ：")

        if "番號" in label or "番号" in label or "ID" in label:
            info["code"] = value
        elif "時間" in label or "时间" in label or "分鐘" in label or "時長" in label:
            info["duration"] = value
        elif "日期" in label:
            info["release_date"] = value
        elif "導演" in label or "导演" in label:
            info["director"] = value
        elif "片商" in label or "制作" in label or "メーカー" in label or "製作商" in label:
            info["studio"] = value
        elif "發行" in label or "发行" in label:
            info["label"] = value
        elif "系列" in label:
            info["series"] = value
        elif "評分" in label or "评分" in label:
            m = re.search(r"([\d.]+)", value)
            if m:
                info["score"] = m.group(1)
            mc = re.search(r"([\d,]+)\s*人", value)
            if mc:
                info["score_count"] = mc.group(1).replace(",", "")

    # 评分兜底（部分页面评分在独立节点）
    if not info["score"]:
        score_tag = soup.select_one("span.score-stars")
        if score_tag and score_tag.parent:
            txt = score_tag.parent.get_text(" ", strip=True)
            m = re.search(r"([\d.]+)", txt)
            if m:
                info["score"] = m.group(1)
            mc = re.search(r"([\d,]+)\s*人", txt)
            if mc:
                info["score_count"] = mc.group(1).replace(",", "")

    # 演员（限定在「演員」面板内，过滤掉非演员链接）
    actors = []
    actor_block = None
    for panel in panels:
        strong = panel.find("strong")
        if strong and ("演員" in strong.get_text() or "演员" in strong.get_text()):
            actor_block = panel
            break
    actor_scope = actor_block or soup
    for a in actor_scope.select("a[href*='/actors/']"):
        name = a.get_text(strip=True)
        if name and name not in [x["name"] for x in actors]:
            actors.append({"name": name, "avatar": ""})
    info["actors"] = actors

    # 类别 / 标签
    tags = []
    for a in (soup.select("a[href*='/tags']") or soup.select("a[href*='/genres/']")):
        t = a.get_text(strip=True)
        if t and t not in tags:
            tags.append(t)
    info["tags"] = tags

    # 样品图（预览图）。JavDB 当前页面同时存在旧 tile-item、fancybox
    # 灯箱和懒加载 picture/source 标记；优先原图链接并去重。
    samples, sample_seen = [], set()
    selectors = (
        "div.preview-images a[href], .tile-images.preview-images a[href], "
        "a[data-fancybox='gallery'][href], a[data-fancybox^='preview'][href]"
    )
    for a in soup.select(selectors):
        img = a.find("img")
        source = a.find("source")
        candidates = [
            a.get("href"), a.get("data-src"),
            img.get("data-src") if img else "", img.get("data-original") if img else "",
            source.get("srcset") if source else "", img.get("src") if img else "",
        ]
        full = next((str(v).split(",", 1)[0].strip().split(" ", 1)[0]
                     for v in candidates if v and _looks_like_image(str(v))), "")
        full = _abs(full) if full else ""
        if full and full not in sample_seen:
            sample_seen.add(full)
            samples.append(full)
    info["samples"] = samples[:30]

    # 磁力链
    magnets = []
    for item in soup.select("#magnets-content .item, div.magnet-links .item"):
        a = item.select_one("a[href^='magnet:']") or item.select_one("a[href]")
        if not a:
            continue
        link = a.get("href", "")
        if not link.startswith("magnet:"):
            continue
        name_tag = item.select_one(".name") or a
        name = name_tag.get_text(strip=True)
        meta_tag = item.select_one(".meta")
        size = meta_tag.get_text(strip=True) if meta_tag else ""
        date_tag = item.select_one(".date .time, .time")
        date = date_tag.get_text(strip=True) if date_tag else ""
        tag_texts = [t.get_text(strip=True) for t in item.select(".tags .tag")]
        magnets.append({
            "name": name,
            "link": link,
            "size": size,
            "date": date,
            "hd": any("高清" in t or "HD" in t.upper() for t in tag_texts),
            "subtitle": any("字幕" in t for t in tag_texts),
            "is_ltx": any(_LTX_MAGNET_NAME.search(t) for t in [name, *tag_texts]),
        })
    info["magnets"] = magnets
    info["has_ltx_magnet"] = any(magnet["is_ltx"] for magnet in magnets)

    # 简介（JavDB 多数无简介，保留兜底）
    desc_tag = soup.select_one("div.movie-summary p") or soup.select_one("div.summary p")
    if desc_tag:
        info["description"] = desc_tag.get_text(strip=True)

    return info


# ──────────────────────────────────────────────
# 连通诊断：判断「是否需要日本 IP / 是否被 CF 拦截」
# ──────────────────────────────────────────────
async def _probe_exit_ip(proxy: Optional[str]) -> dict:
    """通过相同代理查询出口 IP 所在国家，判断是否日本节点。"""
    try:
        async with httpx.AsyncClient(proxy=proxy or None, timeout=10, follow_redirects=True) as client:
            resp = await client.get("http://ip-api.com/json/?fields=status,country,countryCode,query,isp")
        if resp.status_code == 200:
            d = resp.json()
            if d.get("status") == "success":
                return {
                    "ip": d.get("query", ""),
                    "country": d.get("country", ""),
                    "country_code": d.get("countryCode", ""),
                    "isp": d.get("isp", ""),
                    "is_japan": d.get("countryCode", "") == "JP",
                }
        return {"error": f"ip-api HTTP {resp.status_code}"}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


async def _probe_flaresolverr_exit_ip(flaresolverr_url: str,
                                      proxy: Optional[str]) -> dict:
    """Measure the browser's real egress, not the backend httpx process."""
    html, _status, error = await _fetch_via_flaresolverr(
        "https://api.ipify.org?format=json", flaresolverr_url, proxy,
        _flaresolverr_cookies(), PRIO_DETAIL)
    if error or not html:
        return {"error": error or "FlareSolverr 未返回出口 IP"}
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
    match = re.search(r'"ip"\s*:\s*"([^" ]+)"', text)
    if not match:
        match = re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text)
    if not match:
        return {"error": "无法从 FlareSolverr 响应识别出口 IP"}
    ip = match.group(1) if match.lastindex else match.group(0)
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            resp = await client.get(
                f"http://ip-api.com/json/{ip}?fields=status,country,countryCode,query,isp")
        data = resp.json()
        if resp.status_code == 200 and data.get("status") == "success":
            return {
                "ip": data.get("query", ip), "country": data.get("country", ""),
                "country_code": data.get("countryCode", ""), "isp": data.get("isp", ""),
                "is_japan": data.get("countryCode", "") == "JP",
                "measured_via": "flaresolverr",
            }
    except Exception:
        pass
    return {"ip": ip, "measured_via": "flaresolverr"}


def _inspect_page(html: str) -> dict:
    """
    在解析不到片源时，提取页面标题与可见文本片段，
    并判断返回的是什么页面（年龄门 / 登录墙 / 地区限制 / 验证）。
    """
    soup = BeautifulSoup(html or "", "html.parser")
    title = ""
    t = soup.select_one("title")
    if t:
        title = t.get_text(strip=True)
    # 去掉脚本/样式后的可见文本片段
    for tag in soup(["script", "style", "noscript"]):
        tag.extract()
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:300]

    low = (title + " " + text).lower()
    kind = ""
    # 浏览器层错误（FlareSolverr 内 Chrome 报错，多为代理不兼容/连不上）
    if any(k in low for k in ("err_no_supported_proxies", "err_proxy_connection_failed",
                              "err_tunnel_connection_failed", "err_connection_",
                              "this site can’t be reached", "this site can't be reached",
                              "无法访问此网站")):
        kind = "proxy_error"
    elif any(k in low for k in ("over 18", "満18", "已滿18", "已满18", "age verification",
                                "enter site", "確認", "确认", "成人")):
        kind = "age_gate"      # 年龄确认门
    elif any(k in low for k in ("登入", "登录", "sign in", "log in", "登錄")):
        kind = "login_wall"    # 需要登录
    elif any(k in low for k in ("copyright restrictions", "版權限制", "版权限制",
                                "prohibited in the country", "禁止了你的", "禁止了您的",
                                "access to this site is prohibited")):
        kind = "geo_block"     # 因版权封禁所在国家（JavDB 封禁日本本土 IP！）
    elif any(k in low for k in ("not available in your", "地区", "region", "country",
                                "forbidden", "禁止", "无法访问")):
        kind = "region_block"  # 地区/风控拦截
    elif any(k in low for k in ("verify", "human", "turnstile", "captcha", "robot")):
        kind = "captcha"       # 人机验证
    return {"title": title, "snippet": text, "kind": kind}


async def diagnose(proxy: Optional[str] = None) -> dict:
    """
    JavDB 连通诊断。返回：
      - reachable:   是否成功拿到真正的 JavDB 页面
      - cf_blocked:  是否命中 Cloudflare 盾
      - http_status: 列表页 HTTP 状态码
      - item_count:  解析到的列表条目数
      - via:         取页方式（flaresolverr / httpx）
      - exit_ip:     出口 IP 信息（含是否日本节点）
      - page_title / page_snippet / page_kind: 0 条时回显实际页面，辅助定位
      - message:     人类可读结论
    """
    opts = _runtime_options()
    fs_raw = opts.get("flaresolverr_url") or ""
    # 地址留空：诊断时强制重新自动探测一次，并把探到的地址用于本次取页
    fs_auto = ""
    if not fs_raw:
        fs_auto = await _fs_discover(force=True)
        if fs_auto:
            opts = {**opts, "flaresolverr_url": fs_auto}
    fs_effective = fs_raw or fs_auto
    via = "flaresolverr" if fs_effective else "httpx"
    test_url = f"{JAVDB_BASE}/censored?sort_type=0"

    html, status, err = await _fetch_html(test_url, proxy, opts, retries=1)
    fs_proxy = proxy if opts.get("flaresolverr_use_proxy", True) else None
    exit_ip = (await _probe_flaresolverr_exit_ip(fs_effective, fs_proxy)
               if fs_effective else await _probe_exit_ip(proxy))

    # FlareSolverr 实际连通的地址（手填走智能适配结果；留空走自动探测结果）：用于回显
    fs_endpoint = (_fs_resolved(fs_raw) or _normalize_fs_url(fs_raw)) if fs_raw else fs_auto
    fs_cands = _fs_candidates(fs_raw) if fs_raw else ([fs_auto] if fs_auto else [])
    fs_adapted = bool(fs_raw and fs_endpoint and fs_endpoint != _normalize_fs_url(fs_raw))

    cf_blocked = (err == "cf_challenge") or _is_cf_challenge(html, status)
    items = _parse_list(html) if html and not cf_blocked else []
    page = _inspect_page(html) if html else {"title": "", "snippet": "", "kind": ""}
    reachable = bool(html and status == 200 and not err and not cf_blocked
                     and page.get("kind") not in {"age_gate", "login_wall", "region_block",
                                                  "geo_block", "captcha", "proxy_error"})
    parsed = bool(items)

    # 解析不到片源时，看看实际拿到的是什么页面
    # JavDB 因版权封禁所在国家——重点：JavDB 封禁「日本本土 IP」，要换成非日本节点
    _cc = exit_ip.get("country_code", "")
    _country = exit_ip.get("country", "该国家")
    geo_msg = (f"JavDB 因版权限制封禁了你出口 IP 所在国家（{_country}{('/'+_cc) if _cc else ''}）的访问。"
               "特别注意：JavDB 会封禁『日本本土 IP』，所以日本节点反而不可用。"
               "请改用非日本节点（如美国/香港/台湾/新加坡等）的住宅 IP 后重测。")
    kind_msg = {
        "proxy_error": ("FlareSolverr 内置浏览器无法使用该代理（ERR_NO_SUPPORTED_PROXIES 等）。"
                        "若代理带账号密码，本版已自动拆分重试；仍失败请：① 关闭「FlareSolverr 复用代理」让其走自身出口，"
                        "或 ② 换成无认证的 http 代理。"),
        "geo_block": geo_msg,
        "age_gate": "返回的是「年龄确认门」页面：FlareSolverr 未带 over18 Cookie 或未通过年龄确认。",
        "login_wall": "返回的是「登录页」：该 IP 被要求登录，建议在设置中填入登录后的 Cookie。",
        "region_block": "返回的是「地区限制 / 风控拦截」页面：机房 IP 常被限制，建议换其它地区的住宅 IP。",
        "captcha": "返回的是「人机验证」页面：需要 FlareSolverr 正确过验证或更换 IP。",
    }

    if parsed:
        message = f"连接正常，解析到 {len(items)} 条最新片源。"
    elif reachable:
        message = "页面已连接，但未解析到影片卡片；页面结构可能变化。"
    elif err and err.startswith("flaresolverr"):
        # 直接回传 FlareSolverr 自身的报错，便于定位（如 cookies 格式 / 过盾失败 / 超时）
        message = f"FlareSolverr 报错：{err.split('flaresolverr:', 1)[-1].strip() or err}"
    elif cf_blocked:
        message = ("命中 Cloudflare 盾。建议配置 FlareSolverr，或在设置中填入浏览器导出的 "
                   "cf_clearance Cookie。")
    elif page.get("kind") in kind_msg:
        message = kind_msg[page["kind"]]
    elif err and err.startswith("HTTP"):
        message = f"JavDB 返回 {err}，可能为风控拦截或节点不可达。"
    elif err:
        message = f"请求失败：{err}。检查代理是否可访问 javdb.com。"
    else:
        message = "未解析到条目，页面结构可能变化或被拦截。"

    # 给出「IP 国家是否合适」/「代理是否异常」的提示
    ip_hint = ""
    if exit_ip.get("error"):
        # 连出口 IP 都查不到（经代理访问 ip-api 失败）→ 代理本身可能挂了
        ip_hint = (f"出口 IP 探测失败（{exit_ip.get('error')}）：很可能是代理本身不通/不稳。"
                   f"请先确认代理可正常访问外网，再重测 JavDB。")
    elif exit_ip.get("country_code"):
        if reachable:
            ip_hint = f"当前出口 IP 在 {exit_ip.get('country')}，可正常访问。"
        elif exit_ip.get("is_japan"):
            # JavDB 封禁日本本土 IP——这是日本节点不可用的根因
            ip_hint = "当前出口 IP 在日本，而 JavDB 因版权封禁日本本土 IP，请换非日本节点（美国/香港/台湾/新加坡等）。"
        elif page.get("kind") not in ("geo_block", "proxy_error"):
            ip_hint = (f"当前出口 IP 在 {exit_ip.get('country')}（{exit_ip.get('country_code')}），"
                       f"ISP 为 {exit_ip.get('isp', '')}。若被限制可尝试更换其它地区的住宅 IP。")

    # 上游 5xx（HTTP 500/502/504）多为代理或 FlareSolverr 到上游链路问题，单独点明
    if not reachable and not cf_blocked and (err or "").startswith("HTTP 5"):
        message = f"上游返回 {err}（多为代理/FlareSolverr 到 JavDB 的链路错误，非 CF 盾）。"

    # FlareSolverr 地址提示
    fs_hint = ""
    if fs_auto and fs_endpoint:
        # 地址留空、由程序自动探测到的：告知探到的地址，用户可不填、保持自动
        fs_hint = (f"已自动探测到 FlareSolverr：{fs_endpoint}（地址栏留空即自动使用，无需手填；"
                   f"也可把它固定填进设置）。")
    elif fs_adapted and fs_endpoint:
        fs_hint = f"已自动把 FlareSolverr 地址适配为 {fs_endpoint} 并连通（建议把设置里的地址直接改成它）。"
    elif not fs_effective and not reachable:
        # 留空且没探到：提示自动探测的前提
        fs_hint = ("未自动探测到可用的 FlareSolverr（地址栏留空时会自动找本机/同宿主机的 8191）。"
                   "若已自行部署，请确认它在运行；或直接在地址栏手填它的 URL。")

    return {
        "reachable": reachable,
        "parsed": parsed,
        "cf_blocked": cf_blocked,
        "http_status": status,
        "item_count": len(items),
        "via": via,
        "fs_endpoint": fs_endpoint,          # 实际连通的 FlareSolverr 地址（智能适配结果）
        "fs_candidates": fs_cands,           # 本次自动尝试过的候选地址（按顺序）
        "fs_adapted": fs_adapted,            # 是否对用户填写的地址做了自动改写
        "error": err,
        "exit_ip": exit_ip,
        "page_title": page.get("title", ""),
        "page_snippet": page.get("snippet", ""),
        "page_kind": page.get("kind", ""),
        "message": (message + (" " + fs_hint if fs_hint else "")
                    + (" " + ip_hint if ip_hint else "")).strip(),
    }
