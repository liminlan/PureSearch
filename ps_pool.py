# -*- coding: utf-8 -*-
"""
ps_pool.py —— 纯净搜索的「源池治理 + 分类打标 + 空档兜底」三件套（可独立测试，也可被 server.py 直接 import）

三个能力：
1) SourcePool：1.5s 硬超时 + 连续 3 次失败熔断（同一源 3 次失败后直接从并发里剔除，不再发请求）
2) tag_category：给每条结果补 category = video / code / website / film / general
3) fill_category：某分类少于 N 条时，用 DuckDuckGo 文本搜索 + 本地 SQLite 站点库补齐

依赖：aiohttp（标准库之外唯一依赖）；SQLite 用内置 sqlite3（FTS5 已确认可用）
"""

import asyncio
import json
import os
import random
import re
import sqlite3
import time
import urllib.parse

try:
    import aiohttp
    HAS_AIOHTTP = True
except ImportError:                                     # 没装 aiohttp 就退回线程池 + urllib
    HAS_AIOHTTP = False

DEFAULT_TIMEOUT = 1.5          # 单源超时：1.5 秒，超了就当它不存在
FAIL_LIMIT = 3                 # 连续失败 N 次熔断
COOLDOWN_S = 300               # 熔断后冷却 5 分钟，冷却结束自动重新参赛
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "source_health.json")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")


# =========================================================================
# 1. 健康度 + 熔断
# =========================================================================

# 全局字典，跨请求存活：{源名: {fail, ok, skip_until, reason, last_ms}}
SOURCE_HEALTH = {}


def health_of(name):
    return SOURCE_HEALTH.setdefault(
        name, {"fail": 0, "ok": 0, "skip_until": 0.0, "reason": "", "last_ms": 0})


def load_health(path=STATE_FILE):
    """进程重启后没必要重新踩一遍坑，把熔断状态读回来。"""
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                SOURCE_HEALTH.update(json.load(f) or {})
        except Exception:
            pass
    return SOURCE_HEALTH


def save_health(path=STATE_FILE):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(SOURCE_HEALTH, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def should_skip(name, now=None):
    """熔断期内直接跳过：连请求都不发，省下 1.5 秒。"""
    h = health_of(name)
    return h["skip_until"] > (now or time.time())


def mark_ok(name, ms=0):
    h = health_of(name)
    h["fail"] = 0
    h["ok"] += 1
    h["skip_until"] = 0.0
    h["reason"] = ""
    h["last_ms"] = int(ms)


def mark_fail(name, reason="fail", ms=0):
    """失败计数 +1，到 3 次就打上冷却时间。空结果也算失败（返回 0 条的源和 403 的源一样没用）。"""
    h = health_of(name)
    h["fail"] += 1
    h["reason"] = reason
    h["last_ms"] = int(ms)
    if h["fail"] >= FAIL_LIMIT:
        h["skip_until"] = time.time() + COOLDOWN_S


def pool_status():
    """给前端「采集源管理」页看的快照。"""
    now = time.time()
    out = []
    for name, h in sorted(SOURCE_HEALTH.items()):
        out.append({
            "name": name,
            "fail": h["fail"],
            "ok": h["ok"],
            "state": "cooling" if h["skip_until"] > now else ("dead" if h["fail"] >= FAIL_LIMIT else "alive"),
            "cool_left": int(max(0, h["skip_until"] - now)),
            "reason": h["reason"],
            "ms": h["last_ms"],
        })
    return out


# =========================================================================
# 2. 并发抓取：1.5s 超时 + 熔断跳过
# =========================================================================

async def _fetch_text(session, url, timeout, headers=None, method="GET", data=None):
    hdr = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        hdr.update(headers)
    if session is None:                                  # 无 aiohttp 时的降级路径
        import urllib.request

        def _blocking():
            req = urllib.request.Request(url, headers=hdr, method=method, data=data)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "ignore")
        return await asyncio.wait_for(asyncio.to_thread(_blocking), timeout)
    async with session.request(method, url, headers=hdr, data=data,
                               timeout=aiohttp.ClientTimeout(total=timeout), ssl=False) as r:
        return r.status, await r.text(errors="ignore")


async def search_one(session, src, q, timeout=DEFAULT_TIMEOUT, parser=None):
    """抓一个源。返回 (items, err)。注意：空结果按失败计，抛给调用方统一处理。"""
    name = src["name"]
    t0 = time.time()
    url = src["api"]
    url = url.replace("{q}", urllib.parse.quote(q))
    try:
        status, text = await asyncio.wait_for(_fetch_text(session, url, timeout), timeout + 0.2)
    except asyncio.TimeoutError:
        return None, ("timeout", int((time.time() - t0) * 1000))
    except Exception as e:
        return None, ("error:" + type(e).__name__, int((time.time() - t0) * 1000))

    ms = int((time.time() - t0) * 1000)
    if status >= 400:                                    # 403/404 直接标出来，别伪装成解析失败
        return None, ("http%d" % status, ms)
    try:
        items = (parser or default_parser)(text, src)
    except Exception:
        return None, ("parse:not-json", ms)
    if not items:
        return None, ("empty", ms)
    return items, ("ok", ms)


def default_parser(text, src):
    """MacCMS JSON 解析：{"code":1,"list":[{vod_name, vod_pic, vod_remarks, vod_id}]}"""
    d = json.loads(text)
    out = []
    for it in (d.get("list") or []):
        out.append({
            "title": it.get("vod_name") or "",
            "cover": it.get("vod_pic") or "",
            "note": it.get("vod_remarks") or "",
            "url": "%s?ac=detail&ids=%s" % (src["api"].split("?")[0], it.get("vod_id")),
            "source": src["name"],
            "duration": it.get("vod_duration") or "",
            "raw_class": it.get("vod_class") or "",
            "playable": True,
        })
    return out


async def search_pool(q, sources, timeout=DEFAULT_TIMEOUT, parser=None):
    """
    一次搜索的全部源。熔断中的源连请求都不发。
    返回 {items, skipped, failed, took_ms}
    """
    t0 = time.time()
    live, skipped = [], []
    for s in sources:
        if not s.get("enabled", True):
            continue
        (skipped if should_skip(s["name"]) else live).append(s)

    items, failed = [], []
    if live:
        conn = aiohttp.TCPConnector(limit=40, force_close=True) if HAS_AIOHTTP else None
        session = aiohttp.ClientSession(connector=conn) if HAS_AIOHTTP else None
        try:
            tasks = [asyncio.create_task(search_one(session, s, q, timeout, parser)) for s in live]
            for s, fu in zip(live, tasks):
                got, (reason, ms) = await fu
                if got:
                    mark_ok(s["name"], ms)
                    items.extend(tag_category(got, s))
                else:
                    mark_fail(s["name"], reason, ms)
                    failed.append({"name": s["name"], "reason": reason, "ms": ms})
        finally:
            if session:
                await session.close()
    return {"items": items, "skipped": [s["name"] for s in skipped], "failed": failed,
            "took_ms": int((time.time() - t0) * 1000)}


def search_pool_blocking(q, sources, timeout=DEFAULT_TIMEOUT, parser=None):
    """给 ThreadingHTTPServer 用的同步入口（server.py 是线程模型，不能直接 await）。"""
    return asyncio.run(search_pool(q, sources, timeout, parser))


# =========================================================================
# 3. 分类打标
# =========================================================================

# 源级配置：一个源整体属于什么类。项目里 20 个 MacCMS 源都是video，Gitee/GitHub 是 code
SOURCE_CATEGORY = {
    "Gitee": "code", "GitHub": "code", "Stack Overflow": "code", "npm": "code", "CSDN": "code",
    "豆瓣": "film", "B站": "video", "B站影视": "film",
    "站点目录": "website",
}

# 规则级兜底：拿不到源级配置时，按 URL host / 文本特征猜
HOST_RULES = [
    (r"github\.com|gitee\.com|stackoverflow\.com|npmjs\.com|pypi\.org|segmentfault\.com|juejin\.cn", "code"),
    (r"movie\.douban\.com|imdb\.com|themoviedb\.org|maoyan\.com", "film"),
    (r"bilibili\.com|iqiyi\.com|youku\.com|mgtv\.com|v\.qq\.com", "video"),
]
TEXT_RULES = [
    (r"源码|代码库|repository|SDK|框架|插件|库|API 文档", "code"),
    (r"电影|电视剧|剧集|综艺|影评|豆瓣评分", "film"),
]

VALID_CATS = ("video", "code", "website", "film", "general")


def _guess_category(item, src):
    name = (src or {}).get("name") or ""
    if name in SOURCE_CATEGORY:
        return SOURCE_CATEGORY[name]
    url = (item.get("url") or "")
    for pat, cat in HOST_RULES:
        if re.search(pat, url, re.I):
            return cat
    # MacCMS 的 vod_class 字段基本就是「动作片/喜剧片/国产剧」这类，有值一律算影视
    if (item.get("raw_class") or "").strip():
        return "video"
    for pat, cat in TEXT_RULES:
        if re.search(pat, (item.get("title") or "") + " " + (item.get("desc") or "")):
            return cat
    return "general"


def tag_category(items, src=None):
    """给每条结果补 category（幂等：已有合法值不覆盖）。"""
    out = []
    for it in items or []:
        it = dict(it)
        if it.get("category") not in VALID_CATS:
            it["category"] = _guess_category(it, src)
        it["src"] = it.get("source") or (src or {}).get("name") or ""
        out.append(it)
    return out


def split_by_category(items):
    buckets = {c: [] for c in VALID_CATS}
    for it in items:
        buckets[it.get("category", "general")].append(it)
    return buckets


# =========================================================================
# 4. 空分类兜底：DuckDuckGo + 本地 SQLite 站点库
# =========================================================================

DDG_ENDPOINTS = ("https://html.duckduckgo.com/html/", "https://lite.duckduckgo.com/lite/")


def _ddg_parse(html):
    """极简解析：result__a 链接 + result__snippet 摘要（lite 版结构略有差异，正则都兜住）。"""
    out = []
    for m in re.finditer(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html, re.I | re.S):
        href, title = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if "uddg=" in href:                                # DDG 的外链跳转，取出真地址
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query)
            href = urllib.parse.unquote(qs.get("uddg", [href])[0])
        out.append({"title": title, "url": href, "cover": "", "source": "DuckDuckGo",
                    "desc": "", "category": "website", "playable": False})
    for m in re.finditer(r'<a[^>]+class="result-link"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html, re.I | re.S):
        href, title = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
        out.append({"title": title, "url": href, "cover": "", "source": "DuckDuckGo",
                    "desc": "", "category": "website", "playable": False})
    return out


async def ddg_web(q, limit=8, timeout=4.0):
    """DuckDuckGo 纯文本搜索（不要 key）。国内网络实测基本连不上（本次 13.9s 返回 0 条），
    只当最后保险；能用就传自己的 bing_web 进来，别指望它。"""
    if not HAS_AIOHTTP:
        return []
    form = {"q": q, "kl": "wt-wt", "df": ""}
    async with aiohttp.ClientSession() as session:
        for ep in DDG_ENDPOINTS:
            try:
                async with session.post(ep, data=form, headers={"User-Agent": UA},
                                        timeout=aiohttp.ClientTimeout(total=timeout), ssl=False) as r:
                    if r.status != 200:
                        continue
                    html = await r.text(errors="ignore")
                got = _ddg_parse(html)
                if got:
                    return got[:limit]
            except Exception:
                continue
    return []


# ---- 本地站点库（SQLite + FTS5） -----------------------------------------

SITES_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sites.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sites(
    id       INTEGER PRIMARY KEY,
    name     TEXT NOT NULL,
    url      TEXT NOT NULL,
    desc     TEXT DEFAULT '',
    category TEXT DEFAULT 'website',
    keywords TEXT DEFAULT '',        -- 空格分隔：中文别名 / 拼音 / 英文名
    host     TEXT DEFAULT '',
    weight   INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sites_host ON sites(host);
CREATE VIRTUAL TABLE IF NOT EXISTS sites_fts USING fts5(
    name, desc, keywords, content='sites', content_rowid='id', tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS sites_ai AFTER INSERT ON sites BEGIN
    INSERT INTO sites_fts(rowid, name, desc, keywords) VALUES (new.id, new.name, new.desc, new.keywords);
END;
"""


def init_sites_db(path=SITES_DB, rows=None):
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    if rows:
        cur = conn.execute("SELECT COUNT(*) FROM sites")
        if cur.fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO sites(name,url,desc,category,keywords,host,weight) VALUES(?,?,?,?,?,?,?)",
                [(r["name"], r["url"], r.get("desc", ""), r.get("category", "website"),
                  r.get("keywords", ""), urllib.parse.urlsplit(r["url"]).netloc, r.get("weight", 0))
                 for r in rows])
            conn.commit()
    conn.commit()
    return conn


def search_sites(q, limit=8, path=SITES_DB, exclude_hosts=()):
    """先 FTS5 全文，再 LIKE 补（中文短词 FTS 分词有时打不出，LIKE 兜住）。"""
    if not os.path.exists(path):
        return []
    conn = sqlite3.connect(path)
    out, seen = [], set()

    def push(row):
        if row[0] in seen:
            return
        host = row[1] or ""
        if host in exclude_hosts:
            return
        seen.add(row[0])
        out.append({"id": row[0], "title": row[0], "url": row[1], "desc": row[2],
                    "source": "站点目录", "category": row[3], "playable": False})

    try:
        try:
            for row in conn.execute(
                    "SELECT name,url,desc,category FROM sites_fts WHERE sites_fts MATCH ? ORDER BY rank LIMIT ?",
                    (_fts_query(q), limit * 2)):
                push(row)
        except sqlite3.OperationalError:
            pass
        if len(out) < limit:
            like = "%" + q.strip() + "%"
            for row in conn.execute(
                    "SELECT name,url,desc,category FROM sites WHERE name LIKE ? OR keywords LIKE ? "
                    "OR desc LIKE ? ORDER BY weight DESC LIMIT ?", (like, like, like, limit * 3)):
                push(row)
    finally:
        conn.close()
    return out[:limit]


def _fts_query(q):
    """把用户输入拆成 OR 词项，避免整句当短语查不到。"""
    toks = [t for t in re.split(r"[^\w\u4e00-\u9fff]+", q) if t]
    if not toks:
        toks = [q]
    return " OR ".join('"%s"' % t.replace('"', "") for t in toks)


async def fill_category(items, q, category="website", min_n=5, limit=10,
                        web_fn=None, exclude_hosts=(), db_path=SITES_DB):
    """
    某分类少于 min_n 条时的兜底，顺序是：
      1) 本地站点库（离线、稳、~1ms）
      2) web_fn：你自己传进来的通用 Web 搜索（项目里已有的 bing_web 最合适）
      3) 没传 web_fn 时才回落到 DuckDuckGo（国内网络实测经常不可达，只当最后保险）

    web_fn 需是 async 函数，签名 (q, limit) -> list[item]。
    """
    have = sum(1 for it in items if it.get("category") == category)
    if have >= min_n:
        return items, {"triggered": False, "have": have, "added": 0}

    need = min_n - have
    added = []

    local = search_sites(q, limit=need, path=db_path, exclude_hosts=exclude_hosts)
    for it in local:
        it["fallback"] = "local"
        it["category"] = category
    added.extend(local)

    if len(added) < need:
        try:
            got = await (web_fn(q, need + 4) if web_fn else ddg_web(q, need + 4))
        except Exception:
            got = []
        hosts = {urllib.parse.urlsplit(it["url"]).netloc for it in items} | set(exclude_hosts)
        for it in got or []:
            h = urllib.parse.urlsplit(it.get("url") or "").netloc
            if not h or h in hosts:
                continue
            hosts.add(h)
            it = dict(it)
            it["category"] = category
            it["fallback"] = "web"
            added.append(it)
            if len(added) >= need:
                break

    return items + added, {"triggered": True, "have": have, "added": len(added),
                           "by": {"local": len(local), "web": len(added) - len(local)}}


def fill_category_blocking(items, q, category="website", min_n=5, limit=10,
                           web_fn=None, exclude_hosts=()):
    """同步入口：web_fn 可以塞项目里现成的 bing_web（线程里跑，包装成 async 而已）。"""
    async def _wrapped(qq, n):
        if web_fn is None:
            return []
        return await asyncio.to_thread(web_fn, qq, n) if not asyncio.iscoroutinefunction(web_fn) else await web_fn(qq, n)
    return asyncio.run(fill_category(items, q, category, min_n, limit,
                                     _wrapped if web_fn else None, exclude_hosts))


# =========================================================================
# 5. 自测入口：python ps_pool.py
# =========================================================================

if __name__ == "__main__":
    load_health()
    print("aiohttp:", HAS_AIOHTTP, "| 已记录健康状态的源:", len(SOURCE_HEALTH))
    demo = [{"name": "无尽资源", "api": "https://api.wujinapi.com/api.php/provide/vod?ac=videolist&wd={q}"},
            {"name": "光速资源", "api": "https://api.guangsuapi.com/api.php/provide/vod?ac=videolist&wd={q}"}]
    r = search_pool_blocking("中国", demo)
    print("结果:", len(r["items"]), "条 | 失败:", r["failed"], "| 跳过:", r["skipped"], "| 耗时:", r["took_ms"], "ms")
    print(json.dumps(pool_status(), ensure_ascii=False, indent=1))
