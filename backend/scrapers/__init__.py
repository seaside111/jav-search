"""
刮削器聚合器（V1.3）— 列表抓取 / 详情抓取分离架构

设计：
  - search()      只抓「列表页」，快速返回卡片级条目（番号/标题/封面/日期/评分），
                  可一次拿 300-500 条；详情留待按需抓取。
  - enrich()      按需抓取若干条目的详情（演员/标签/导演/简介），供前台翻页时
                  预取当前页+下一页，或打开详情弹窗时懒加载。
  - get_latest()  抓取数据源首页最新片源，用于未搜索时的首页展示。
"""
import asyncio
import re
from typing import Optional

from javdb_app import LATEST_APP_TIMEOUT, fc2_number, load_session
from . import javbus, javdb, avsox, avmoo, fc2, dmm, jav321
from . import _detailcache

SEARCH_MODE_CODE = "code"
SEARCH_MODE_ACTOR = "actor"
SEARCH_MODE_KEYWORD = "keyword"

# 数据源注册表：name -> module
SOURCE_MODULES = {
    "javbus": javbus,
    "javdb": javdb,
    "avsox": avsox,
    "avmoo": avmoo,
    "fc2": fc2,        # V1.4.3：FC2-PPV 专用源（fc2ppvdb.com，无码/素人）
    "dmm": dmm,
}

DETAIL_FALLBACK_MODULES = {
    # Detail-only fallback. Config migration intentionally keeps JAV321 out of
    # normal search/latest source lists; the detail resolver may call it after
    # JavBus conclusively returns no samples.
    "jav321": jav321,
}

# 合并时来源优先级（数字小者优先，作为主条目保留封面/标题）
# FC2 番号体系独立、不与其它源重叠，优先级随意，置末即可
# JavBus remains the stable primary source; JavDB supplies guarded detail and
# artwork fallback. JAV321 was retired from runtime because its result pages
# frequently expose non-image/expired artwork URLs that suppressed valid covers.
_SOURCE_PRIORITY = {"javbus": 0, "javdb": 1, "dmm": 2,
                    "avmoo": 3, "avsox": 4, "fc2": 5}


def _cover_candidate(item: dict) -> dict | None:
    url = (item.get("cover") or "").strip()
    thumb = (item.get("cover_thumb") or "").strip()
    if not url and not thumb:
        return None
    return {"url": url, "thumb": thumb, "source": item.get("source", "")}


def _normalize_code(code: str) -> str:
    """Canonical comparison key that accepts FC2 and FC2-PPV spelling variants."""
    if num := fc2_number(code):
        return f"FC2PPV{num}"
    return re.sub(r"[^A-Z0-9]", "", (code or "").upper())


def _exact_code_rows(rows: list[dict], query: str) -> list[dict]:
    """Keep only exact, case-insensitive code matches for a code search."""
    wanted = _normalize_code(query)
    if not wanted:
        return []
    return [row for row in (rows or [])
            if _normalize_code(row.get("code", "")) == wanted]


def _merge_detail_collections(target: dict, supplemental: dict) -> None:
    for field in ("tags", "samples"):
        if supplemental.get(field):
            target[field] = list(dict.fromkeys([*(target.get(field) or []), *supplemental[field]]))

    if supplemental.get("actors"):
        actors = {}
        for actor in [*(target.get("actors") or []), *supplemental["actors"]]:
            name = actor.get("name", "") if isinstance(actor, dict) else ""
            if not isinstance(name, str) or not (key := name.strip().casefold()):
                continue
            previous = actors.setdefault(key, actor)
            if actor.get("avatar") and not previous.get("avatar"):
                actors[key] = {**previous, "avatar": actor["avatar"]}
        target["actors"] = list(actors.values())

    if supplemental.get("magnets"):
        magnets = {}
        for magnet in [*(target.get("magnets") or []), *supplemental["magnets"]]:
            link = magnet.get("link") if isinstance(magnet, dict) else None
            if not isinstance(link, str) or not link:
                continue
            match = re.search(r"btih:([a-z0-9]+)", link, re.IGNORECASE)
            key = (match.group(1) if match else link).lower()
            previous = magnets.setdefault(key, magnet)
            if magnet.get("is_ltx") and not previous.get("is_ltx"):
                magnets[key] = {**previous, "is_ltx": True}
        target["magnets"] = list(magnets.values())


def _merge_lists(lists_by_source: list[tuple[str, list[dict]]]) -> list[dict]:
    """
    多来源列表按番号合并去重。保留优先级高的来源为主条目，
    其它来源补充缺失字段，并记录命中的来源集合。
    无番号的条目（少数）按 URL 独立保留。
    """
    merged: dict[str, dict] = {}
    order: list[str] = []

    # 先按来源优先级排序，保证主条目来自高优先级源
    lists_by_source = sorted(lists_by_source, key=lambda x: _SOURCE_PRIORITY.get(x[0], 99))

    for _src, items in lists_by_source:
        for item in items:
            key = _normalize_code(item.get("code", "")) or ("url:" + item.get("url", ""))
            if not key:
                continue
            if key not in merged:
                merged[key] = dict(item)
                merged[key]["sources"] = list(item.get("sources") or [item.get("source", "")])
                candidate = _cover_candidate(item)
                merged[key]["cover_candidates"] = [candidate] if candidate else []
                # 记录各来源各自的详情页 URL（供合并卡按需补抓非主来源的样品图/磁力）
                merged[key]["source_urls"] = {}
                order.append(key)
            else:
                ex = merged[key]
                candidate = _cover_candidate(item)
                known_urls = {c.get("url") or c.get("thumb")
                              for c in ex.setdefault("cover_candidates", [])}
                if candidate and (candidate.get("url") or candidate.get("thumb")) not in known_urls:
                    ex["cover_candidates"].append(candidate)
                for source in item.get("sources") or [item.get("source", "")]:
                    if source and source not in ex["sources"]:
                        ex["sources"].append(source)
                # 补充缺失的标量字段（含 1.4.2 新增的评分人数）
                for f in ("cover", "title", "release_date", "score", "score_count",
                           "javdb_zone", "javdb_updated_at", "javdb_preview_id", "javdb_preview_status",
                          "duration", "director", "studio", "label", "series", "description"):
                    if not ex.get(f) and item.get(f):
                        ex[f] = item[f]
                # 列表级磁力角标：任一来源有磁力即标记（JavDB 才提供）
                for flag in ("has_magnet", "javdb_ltx_playable", "has_ltx_magnet"):
                    if item.get(flag):
                        ex[flag] = True
                _merge_detail_collections(ex, item)

            urls = merged[key]["source_urls"]
            candidates = {**(item.get("source_urls") or {})}
            if item.get("source") and item.get("url"):
                candidates[item["source"]] = item["url"]
            for source, url in candidates.items():
                if url and not urls.get(source):
                    urls[source] = url

    return [merged[k] for k in order]


# 单个来源列表抓取的超时（秒）。防止某个慢源（如 JavDB 走 FlareSolverr）
# 把整个结果拖住——超时的源直接丢弃，其余源照常合并返回。
# 搜索要快，超时短些；首页最新是后台加载，可多等以便慢源（JavDB/FlareSolverr）也能进来。
_PER_SOURCE_TIMEOUT = 25.0          # 搜索用
_PER_SOURCE_TIMEOUT_LATEST = 40.0   # 首页最新用
_PER_SOURCE_TIMEOUT_DETAIL = 75.0   # 后台补图：容纳 FlareSolverr 启动、过盾和代理会话
_CODE_LOOKUP_FIRST = 50             # Inspect the complete first result page before limiting output.
_CODE_LOOKUP_MAX = 300              # Same upper bound as the usual frontend search.


async def _run_source(label: str, coro, timeout: float):
    """给单个来源套超时，超时/异常都返回 (label, None)，不拖累其它来源。"""
    try:
        res = await asyncio.wait_for(coro, timeout=timeout)
        return label, res
    except asyncio.TimeoutError:
        print(f"[source] {label} 超时（>{timeout}s），已跳过")
        return label, None
    except Exception as e:
        print(f"[source] {label} 失败: {e!r}")
        return label, None


async def search(
    query: str,
    mode: str = SEARCH_MODE_KEYWORD,
    proxy: Optional[str] = None,
    sources: list[str] = None,
    max_results: int = 300,
    *, interactive: bool = False,
) -> list[dict]:
    """统一列表搜索入口（仅抓列表页，速度快）"""
    if not sources:
        sources = ["javbus", "javdb"]

    tasks = []
    app = interactive and javdb.app_enabled()
    # Library/actor lookups must never spend a user's App session. For an
    # interactive search the all-zone query already includes FC2 matches.
    for src in dict.fromkeys(sources):
        mod = SOURCE_MODULES.get(src)
        if not mod:
            continue
        if app and src == "fc2" and "javdb" in sources and mode != SEARCH_MODE_ACTOR:
            continue
        options = {"allow_app": True} if src in ("fc2", "javdb") and interactive else {}
        tasks.append(_run_source(src, mod.search_list(query, mode, proxy, max_results, **options),
                                 _PER_SOURCE_TIMEOUT))

    paired = await asyncio.gather(*tasks, return_exceptions=True)

    collected = []
    for item in paired:
        if isinstance(item, tuple):
            label, res = item
            if isinstance(res, list) and mode == SEARCH_MODE_CODE:
                res = _exact_code_rows(res, query)
            if isinstance(res, list) and res:
                collected.append((label, res))

    if not collected:
        return []
    if len(collected) == 1:
        return _single_source_rows(collected[0][1], max_results)
    return _merge_lists(collected)[:max_results]


async def search_app_page(query: str, mode: str, max_results: int, page: int):
    rows, info = await javdb.app_search_rows(query, mode, max_results, page)
    if mode == SEARCH_MODE_CODE:
        rows = _exact_code_rows(rows, query)
    return _single_source_rows(rows, max_results), info


def _single_source_rows(rows, max_results):
    for it in rows:
        it.setdefault("sources", [it.get("source", "")])
        it.setdefault("source_urls", {it.get("source", ""): it.get("url", "")})
        candidate = _cover_candidate(it)
        it.setdefault("cover_candidates", [candidate] if candidate else [])
    return rows[:max_results]


async def search_source_status(query: str, mode: str, source: str,
                               proxy: Optional[str] = None,
                               max_results: int = 3,
                               diagnostics: Optional[dict] = None) -> tuple[list[dict], str]:
    """Search one source and preserve whether it completed, timed out, or failed."""
    mod = SOURCE_MODULES.get(source) or DETAIL_FALLBACK_MODULES.get(source)
    if not mod:
        return [], "invalid"
    timeout = (_PER_SOURCE_TIMEOUT_DETAIL
               if source in _FLARESOLVERR_SOURCES else _PER_SOURCE_TIMEOUT)
    lookup_limit = (max(max_results, _CODE_LOOKUP_FIRST)
                    if mode == SEARCH_MODE_CODE else max_results)
    lookup_limit = min(lookup_limit, _CODE_LOOKUP_MAX) if mode == SEARCH_MODE_CODE else lookup_limit

    async def fetch(limit):
        if source == "javdb" and hasattr(mod, "search_list_status"):
            return await mod.search_list_status(query, mode, proxy, limit)
        return await mod.search_list(query, mode, proxy, limit), "ok"

    started = asyncio.get_running_loop().time()
    try:
        rows, status = await asyncio.wait_for(fetch(lookup_limit), timeout=timeout)
        if isinstance(rows, list) and mode == SEARCH_MODE_CODE:
            exact = _exact_code_rows(rows, query)
            # A source that filled the first window may have the exact item later.
            # Only crowded searches pay for a second, bounded lookup.
            if (not exact and status == "ok" and len(rows) >= lookup_limit
                    and lookup_limit < _CODE_LOOKUP_MAX):
                remaining = timeout - (asyncio.get_running_loop().time() - started)
                if remaining <= 0:
                    raise asyncio.TimeoutError
                rows, status = await asyncio.wait_for(fetch(_CODE_LOOKUP_MAX),
                                                      timeout=remaining)
                lookup_limit = _CODE_LOOKUP_MAX
                exact = _exact_code_rows(rows, query)
            if diagnostics is not None:
                diagnostics.update(raw_count=len(rows), lookup_limit=lookup_limit,
                                   exact_count=len(exact), status=status)
            if not exact and rows and status == "ok":
                status = "no_exact"
            # JavBus and dedicated FC2 code lookups can already return complete
            # web details, so they may never pass through enrich() to be cached.
            for row in exact[:max_results]:
                if row.get("detail_loaded") and row.get("url"):
                    _detailcache.put(row["url"], row)
            return exact[:max_results], status
        if diagnostics is not None:
            diagnostics.update(raw_count=len(rows) if isinstance(rows, list) else 0,
                               lookup_limit=lookup_limit, status=status)
        return (rows[:max_results] if isinstance(rows, list) else []), status
    except asyncio.TimeoutError:
        print(f"[source] {source} 超时（>{timeout}s），留待有限重试")
        if diagnostics is not None:
            diagnostics.update(raw_count=0, lookup_limit=lookup_limit, status="timeout")
        return [], "timeout"
    except Exception as e:
        print(f"[source] {source} 失败: {e!r}")
        if diagnostics is not None:
            diagnostics.update(raw_count=0, lookup_limit=lookup_limit, status="error")
        return [], "error"


# 走 FlareSolverr 的来源（JavDB/FC2）专用「全局串行闸」。
# FlareSolverr 是单浏览器实例，不支持并发——多个请求同时打过去只会在它内部排队、
# 互相挤到全部超时。用进程级 Semaphore(1) 让这些请求一个一个来；
# 直连来源（JavBus/AVSOX/AVMOO）不受影响，照常并发。
_FLARESOLVERR_GATE = asyncio.Semaphore(1)
_FLARESOLVERR_SOURCES = ("javdb", "fc2")


def _usable_javbus_cache(detail: Optional[dict]) -> bool:
    # Older entries may lack actor portraits or predate samples and magnets.
    return bool(detail and detail.get("_javbus_extras_checked") and (
        not detail.get("actors") or any((actor.get("avatar") or "").startswith("http")
                                        for actor in detail["actors"])))


async def cached_scrape_detail(code: str, sources: list[str]) -> Optional[dict]:
    """Look up fully loaded metadata without making any upstream requests."""
    from copy import deepcopy

    urls = await asyncio.to_thread(_detailcache.urls_for_code, code)
    if not urls:
        return None
    session = load_session() if "javdb" in sources or "fc2" in sources else None
    wanted = _normalize_code(code)
    matches = {}
    for url in urls:
        keys = [url]
        if session and re.fullmatch(r"https?://(?:www\.)?javdb\.com/v/[a-zA-Z0-9]+(?:[?#].*)?", url):
            keys.insert(0, javdb.app_cache_key(session, url))
        for key in keys:
            row = _detailcache.get(key)
            if not isinstance(row, dict) or not row.get("detail_loaded") or not row.get("title"):
                continue
            if row.get("url") != url or not isinstance(row.get("code"), str) or _normalize_code(row["code"]) != wanted:
                continue
            source = str(row.get("source") or "").lower()
            if source == dmm.SOURCE.lower():
                source = "dmm"
            if source == "javbus" and not _usable_javbus_cache(row):
                continue
            if source == "javdb" and fc2_number(code):
                source = "fc2"
            if source in sources:
                matches.setdefault(source, row)
                break
    return next((deepcopy(matches[src]) for src in sources if src in matches), None)


async def enrich(items: list[dict], proxy: Optional[str] = None,
                 concurrency: int = 10, per_timeout: float = 9.0,
                 with_status: bool = False, interactive: bool = False, javdb_web: bool = False) -> list:
    """
    按需抓取详情。items 为待补全的条目（需含 url + source），
    返回与输入等长、顺序一致的详情列表（失败/超时项为 None）。

    并发策略：
      - 直连来源（JavBus/AVSOX/AVMOO）走 Semaphore(concurrency) 并发，单条快速超时。
        concurrency=10 是直连/代理源的甜点：明显快于 6，又不至于触发 AVSOX 等站限流。
      - 走 FlareSolverr 的来源（JavDB/FC2）走全局 Semaphore(1) 串行，单条放宽到 32s——
        FlareSolverr 单实例不支持并发，串行才能逐条成功而非集体超时（不受上面并发影响）。
    """
    sem = asyncio.Semaphore(concurrency)

    # 是否启用了 FlareSolverr（影响走 FlareSolverr 的来源 JavDB/FC2 的并发与超时）
    # 含「自动探测」：地址留空但已自动探到本机 FlareSolverr 时，同样按走 FS 处理（串行+放宽超时）
    flaresolverr_on = False
    prefer_javdb_app = False
    try:
        from config_manager import load as load_config
        from ._fsgate import auto_endpoint as _fs_auto
        _cfg = load_config()
        prefer_javdb_app = _cfg.get("javdb_app_enabled") is True
        flaresolverr_on = bool((_cfg.get("javdb_flaresolverr_url") or "").strip()
                               or (_cfg.get("fc2_flaresolverr_url") or "").strip()
                               or _fs_auto())
    except Exception:
        pass

    # A saved session scopes local cache entries even if browsing was turned off.
    # Only a single explicit foreground action may fetch a missing App detail.
    session = load_session() if not javdb_web and (prefer_javdb_app or not interactive) and any(
        (item.get("source") or "").lower() == "javdb" for item in items) else None

    async def one(item):
        def result(value, status):
            return (value, status) if with_status else value

        url = item.get("url", "")
        source = (item.get("source", "") or "").lower()
        if source == dmm.SOURCE.lower():
            source = "dmm"
        expected_code = _normalize_code(item.get("code", ""))

        def identity_ok(value: Optional[dict]) -> bool:
            if not value or not expected_code:
                return bool(value)
            actual = _normalize_code(value.get("code", ""))
            return bool(actual) and actual == expected_code

        mod = SOURCE_MODULES.get(source) or DETAIL_FALLBACK_MODULES.get(source)
        if not mod or not url:
            return result(None, "invalid")
        if source == "javdb" and not javdb_web and (prefer_javdb_app or not interactive):
            app_detail = None
            if session:
                app_cache_key = javdb.app_cache_key(session, url)
                app_detail = _detailcache.get(app_cache_key)
                if not identity_ok(app_detail) and interactive and len(items) == 1:
                    async with sem:
                        app_detail = await javdb.fetch_app_detail(url, session)
                    if identity_ok(app_detail):
                        _detailcache.put(app_cache_key, app_detail)
            if identity_ok(app_detail):
                web_detail = _detailcache.get(url)
                if web_detail and _normalize_code(web_detail.get("code", "")) == _normalize_code(app_detail["code"]):
                    app_detail = {**web_detail, **{key: value for key, value in app_detail.items()
                                                  if value or not web_detail.get(key)}}
                return result(app_detail, "ok")
            if interactive:
                return result(None, "app_unavailable")
            # A background cache miss follows the original web/FC2 path below.
        if source == "javdb" and not javdb_web and (num := fc2_number(item.get("code", ""))):
            source, mod, url = "fc2", fc2, f"{fc2.FC2_BASE}/articles/{num}"
        # 缓存命中即直接返回——前台预抓/点开详情/刮削回源共用这份缓存，
        # 「后台已抓过的内容刮削直接拿，没抓过才真去抓」。
        cached = _detailcache.get(url)
        if source == "javbus" and not _usable_javbus_cache(cached):
            cached = None
        if cached is not None:
            if identity_ok(cached):
                return result(cached, "ok")
            _detailcache.discard(url)
            print(f"[enrich] {source} 丢弃番号不一致的详情缓存："
                  f"期望 {item.get('code', '')}，实际 {cached.get('code', '')}")
        use_fs = source in _FLARESOLVERR_SOURCES and flaresolverr_on
        # FlareSolverr 来源需容纳浏览器启动、过盾及认证代理会话；其余保持快速超时。
        gate = _FLARESOLVERR_GATE if use_fs else sem
        timeout = _PER_SOURCE_TIMEOUT_DETAIL if use_fs else per_timeout
        async with gate:
            await asyncio.sleep(0.05)
            try:
                res = await asyncio.wait_for(mod.fetch_detail(url, proxy), timeout=timeout)
                if res and not identity_ok(res):
                    print(f"[enrich] {source} 拒绝番号不一致的详情："
                          f"期望 {item.get('code', '')}，实际 {res.get('code', '')}，url={url}")
                    return result(None, "mismatch")
                if res:                       # 仅缓存成功结果，失败不缓存以便重试
                    _detailcache.put(url, res)
                return result(res, "ok" if res else "empty")
            except asyncio.TimeoutError:
                print(f"[enrich] {source} {url} timeout")
                return result(None, "timeout")
            except Exception as e:
                print(f"[enrich] {source} {url} failed: {e!r}")
                return result(None, "error")

    return await asyncio.gather(*[one(it) for it in items])


async def get_latest(
    proxy: Optional[str] = None,
    sources: list[str] = None,
    per_source: int = 40,
    limits: dict = None,
    javdb_diagnostics: dict | None = None,
    fc2_diagnostics: dict | None = None,
) -> list[dict]:
    """
    抓取各数据源首页最新片源，合并返回（用于首页展示）。
    limits: 各来源单独的条数上限（如 {'javbus':100,'avsox':40}）；
            未指定的来源回退到 per_source。
    """
    if not sources:
        sources = ["javbus", "javdb"]
    limits = limits or {}

    tasks, labels = [], []
    for src in sources:
        mod = SOURCE_MODULES.get(src)
        if not mod or not hasattr(mod, "get_latest"):
            continue
        lim = int(limits.get(src, per_source))
        timeout = _PER_SOURCE_TIMEOUT_LATEST
        if src in ("javdb", "fc2") and javdb.app_enabled():
            timeout += LATEST_APP_TIMEOUT
        diagnostics = {"javdb": javdb_diagnostics, "fc2": fc2_diagnostics}.get(src)
        options = {"diagnostics": diagnostics} if diagnostics is not None else {}
        tasks.append(_run_source(src, mod.get_latest(proxy, lim, **options), timeout))
        labels.append(src)

    paired = await asyncio.gather(*tasks, return_exceptions=True)
    collected = []
    for item in paired:
        if isinstance(item, tuple):
            label, res = item
            if isinstance(res, list) and res:
                collected.append((label, res))

    if not collected:
        return []
    if len(collected) == 1:
        out = collected[0][1]
        for it in out:
            it.setdefault("sources", [it.get("source", "")])
            it.setdefault("source_urls", {it.get("source", ""): it.get("url", "")})
        return out
    return _merge_lists(collected)


def detect_search_mode(query: str) -> str:
    """自动检测搜索模式"""
    query = query.strip()
    # FC2 番号：FC2-PPV-1234567 / FC2PPV1234567 / FC2-1234567（含中间数字，不被通用番号正则覆盖）
    if re.match(r'^(?i:fc2)[-\s]?(?i:ppv)?[-\s]?\d{5,7}$', query):
        return SEARCH_MODE_CODE
    if re.match(r'^[A-Za-z]{1,8}\d{1,4}[-_\s]\d{2,6}[.]?$', query):
        return SEARCH_MODE_CODE
    if re.match(r'^[A-Za-z]{2,8}[-\s]?\d{2,6}$', query):
        return SEARCH_MODE_CODE
    if re.search(r'[぀-ヿ一-鿿]', query) and len(query) <= 10:
        return SEARCH_MODE_ACTOR
    return SEARCH_MODE_KEYWORD
