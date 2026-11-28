#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""纯净搜索 · 站内观看版

一个跑在本机的聚合搜索站：搜到的视频在本页直接播（B 站免费内容优先，
自配采集源兜底），文章在本页直接读，只用一个本地授权中心扫码登录一次。
"""

import base64
import difflib
import hashlib
import html as htmlmod
import http.cookiejar
import json
import mimetypes
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import article

if getattr(sys, "frozen", False):
    # 打包成 exe：只读资源在解包目录，可写数据落在 exe 旁边
    RES_DIR = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    BASE_DIR = os.path.dirname(sys.executable)
else:
    RES_DIR = BASE_DIR = os.path.dirname(os.path.abspath(__file__))

STATIC_DIR = os.path.join(RES_DIR, "static")
SITES_FILE = os.path.join(RES_DIR, "sites.json")
SOURCES_FILE = os.path.join(BASE_DIR, "sources.json")
AUTH_FILE = os.path.join(BASE_DIR, "auth.json")
HOT_FILE = os.path.join(BASE_DIR, "hot.json")

# 首次运行把种子热搜复制到可写目录，之后由 update_daily.py 覆盖
if getattr(sys, "frozen", False) and not os.path.exists(HOT_FILE):
    _seed_hot = os.path.join(RES_DIR, "hot.json")
    if os.path.exists(_seed_hot):
        try:
            shutil.copyfile(_seed_hot, HOT_FILE)
        except Exception:
            pass

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
}

COOKIE_JAR = http.cookiejar.CookieJar()
OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(COOKIE_JAR))

LOOPBACK_OK = ("127.0.0.1", "localhost", "::1")


# =============================================================== 基础工具

def fetch(url, extra=None, timeout=9, opener=None):
    h = dict(HEADERS)
    if extra:
        h.update(extra)
    req = urllib.request.Request(url, headers=h)
    with (opener or OPENER).open(req, timeout=timeout) as r:
        raw = r.read()
        charset = "utf-8"
        m = re.search(r"charset=([\w-]+)", r.headers.get("Content-Type", ""))
        if m:
            charset = m.group(1)
        elif b"charset=" in raw[:2000]:
            m2 = re.search(rb'charset=["\']?([\w-]+)', raw[:2000])
            if m2:
                charset = m2.group(1).decode()
        return raw.decode(charset, "ignore")


def strip_tags(s):
    s = re.sub(r"<(script|style)[^>]*>[\s\S]*?</\1>", " ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", " ", htmlmod.unescape(s)).strip()


def host_of(url):
    try:
        return urllib.parse.urlparse(url).netloc.replace("www.", "")
    except Exception:
        return ""


def unwrap_link(url):
    url = htmlmod.unescape(url or "")
    if "bing.com/ck/a" in url:
        import base64
        m = re.search(r"[?&]u=a1([^&]+)", url)
        if m:
            b64 = m.group(1) + "=" * (-len(m.group(1)) % 4)
            try:
                return base64.urlsafe_b64decode(b64).decode("utf-8", "ignore")
            except Exception:
                pass
    return "https:" + url if url.startswith("//") else url


def fmt_count(n):
    try:
        n = int(n)
    except Exception:
        return ""
    if n >= 100000000:
        return f"{n / 100000000:.1f}亿"
    if n >= 10000:
        return f"{n / 10000:.1f}万"
    return str(n)


def ssrf_ok(url):
    """只挡内网地址，避免这个本地代理被拿去访问局域网。"""
    try:
        scheme = urllib.parse.urlsplit(url).scheme
    except Exception:
        return False
    if scheme not in ("http", "https"):
        return False
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if not host:
        return False
    if host in LOOPBACK_OK:
        return False
    if re.match(r"^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|169\.254\.|127\.)", host):
        return False
    if host == "0.0.0.0":
        return False
    return True


def open_in_browser(u):
    """用「本机默认浏览器」打开一个外链（服务只监听 127.0.0.1，所以这是本机自用能力）。

    用途：页面跑在内嵌浏览器 / webview / PWA 壳里时，前端 window.open 会被静默拦截，
    点了没反应。这里改由后端进程调系统默认浏览器，绕开外壳限制。
    """
    u = (u or "").strip()
    if not u:
        return {"ok": False, "err": "缺少 url"}
    if len(u) > 2048:
        return {"ok": False, "err": "url 过长"}
    if not ssrf_ok(u):                      # 复用同一套白名单：只放行公网 http(s)
        return {"ok": False, "err": "只允许公网 http/https 链接"}
    try:
        if os.name == "nt":
            os.startfile(u)                 # Windows：交给默认浏览器，不阻塞后端
        else:
            webbrowser.open(u, new=2)
        return {"ok": True, "url": u}
    except Exception as e:
        return {"ok": False, "err": str(e)[:100]}


# =============================================================== 封面 / 分片代理

_IMG_CACHE = {}
_IMG_LOCK = threading.Lock()


def proxy_image(url):
    """封面和正文图片都走这里：带上对应站点的 Referer 再转发。
    任意站点都放行（正文图片来自各个网站），但挡内网地址、只放行真正的图片。"""
    if not ssrf_ok(url):
        raise ValueError("不允许的图片地址")
    with _IMG_LOCK:
        hit = _IMG_CACHE.get(url)
    if hit:
        return hit
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Referer": referer_for(url),
                      "Accept": "image/*,*/*;q=0.8"})
    with OPENER.open(req, timeout=8) as r:
        ctype = (r.headers.get("Content-Type") or "").lower()
        if not ctype.startswith("image/"):
            raise ValueError("不是图片")
        data = r.read()
    if len(data) > 6_000_000:
        raise ValueError("图片过大")
    with _IMG_LOCK:
        if len(_IMG_CACHE) > 200:
            _IMG_CACHE.clear()
        _IMG_CACHE[url] = (ctype, data)
    return ctype, data


def referer_for(url):
    """按目标站点给出合适的 Referer：能过防盗链，又不冒充别的站。"""
    try:
        host = urllib.parse.urlparse(url).netloc or ""
    except Exception:
        host = ""
    if "bilibili" in host or "hdslb" in host:
        return "https://www.bilibili.com/"
    if "douban" in host:
        return "https://movie.douban.com/"
    return ("https://" + host + "/") if host else "https://cn.bing.com/"


def proxy_stream(handler, url, referer=None):
    """把上游的视频流/分片透传给浏览器，支持 Range，让进度条能拖。"""
    if not ssrf_ok(url):
        return handler._send(403, b"", "text/plain")
    headers = {"User-Agent": UA, "Referer": referer or referer_for(url)}
    rng = handler.headers.get("Range")
    if rng:
        headers["Range"] = rng
    try:
        req = urllib.request.Request(url, headers=headers)
        resp = OPENER.open(req, timeout=25)
    except urllib.error.HTTPError as e:
        resp = e
    except Exception:
        return handler._send(502, b"")

    ctype = resp.headers.get("Content-Type", "") or ""
    is_playlist = ("mpegurl" in ctype.lower()) or url.split("?")[0].endswith(".m3u8")

    if is_playlist:
        try:
            text = resp.read().decode("utf-8", "ignore")
        except Exception:
            return handler._send(502, b"")
        rewritten = _rewrite_m3u8(text, url, referer or referer_for(url))
        return handler._send(200, rewritten, "application/vnd.apple.mpegurl",
                             cache="no-store", cors=True)

    code = resp.getcode()
    handler.send_response(code)
    for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "ETag"):
        v = resp.headers.get(h)
        if v:
            handler.send_header(h, v)
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    try:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            handler.wfile.write(chunk)
    except Exception:
        pass


def _rewrite_m3u8(text, base_url, referer):
    def prox(u):
        return "/api/stream?u=%s&r=%s" % (
            urllib.parse.quote(u, safe=""), urllib.parse.quote(referer, safe=""))

    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            out.append(line)
            continue
        if s.startswith("#"):
            s = re.sub(r'URI="([^"]+)"',
                       lambda m: 'URI="%s"' % prox(urllib.parse.urljoin(base_url, m.group(1))),
                       s)
            out.append(s)
        else:
            out.append(prox(urllib.parse.urljoin(base_url, s)))
    return "\n".join(out)


# =============================================================== B 站

_MIXIN_IDX = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43,
              5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16,
              24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59,
              6, 63, 57, 62, 11, 36, 20, 34, 44, 52]
_WBI = {"key": None, "at": 0}
_WBI_LOCK = threading.Lock()
_WBI_FILE = os.path.join(BASE_DIR, "wbi.json")
_BVIEW_CACHE = {}


def wbi_key(force=False):
    """B 站搜索接口要 wbi 签名。这个 nav 接口偶尔要 9 秒，
    所以把密钥落盘缓存 6 小时，重启也不用再等。"""
    with _WBI_LOCK:
        if not force:
            if _WBI["key"] and time.time() - _WBI["at"] < 6 * 3600:
                return _WBI["key"]
            try:
                with open(_WBI_FILE, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if d.get("key") and time.time() - d.get("at", 0) < 6 * 3600:
                    _WBI.update({"key": d["key"], "at": d["at"]})
                    return d["key"]
            except Exception:
                pass
        body = fetch("https://api.bilibili.com/x/web-interface/nav",
                     {"Referer": "https://www.bilibili.com/"}, timeout=12)
        d = json.loads(body)["data"]["wbi_img"]
        img = d["img_url"].rsplit("/", 1)[1].split(".")[0]
        sub = d["sub_url"].rsplit("/", 1)[1].split(".")[0]
        raw = img + sub
        key = "".join(raw[i] for i in _MIXIN_IDX)
        _WBI["key"], _WBI["at"] = key, time.time()
        try:
            with open(_WBI_FILE, "w", encoding="utf-8") as f:
                json.dump({"key": key, "at": _WBI["at"]}, f)
        except Exception:
            pass
        return key


def wbi_sign(url, params, mk):
    params = dict(sorted(params.items()))
    params = {k: re.sub(r"[!'()*]", "", str(v)) for k, v in params.items()}
    qs = urllib.parse.urlencode(params)
    return f"{url}?{qs}&w_rid={hashlib.md5((qs + mk).encode()).hexdigest()}"


_BUVID = {}
_BUVID_LOCK = threading.Lock()
BUVID_FILE = os.path.join(BASE_DIR, "buvid.json")


def _install_buvid():
    for name, val in (("buvid3", _BUVID.get("b3")), ("buvid4", _BUVID.get("b4"))):
        if not val:
            continue
        COOKIE_JAR.set_cookie(http.cookiejar.Cookie(
            version=0, name=name, value=val, port=None, port_specified=False,
            domain=".bilibili.com", domain_specified=True, domain_initial_dot=True,
            path="/", path_specified=True, secure=False, expires=None,
            discard=False, comment=None, comment_url=None, rest={}, rfc2109=False))


def ensure_buvid(force=False):
    """B 站对没有 buvid3 的请求会直接甩 HTTP 412。这里拿一个匿名设备指纹补上。"""
    with _BUVID_LOCK:
        if not force and _BUVID.get("b3") and time.time() - _BUVID.get("at", 0) < 12 * 3600:
            return
        if not force:
            try:
                with open(BUVID_FILE, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if d.get("b3") and time.time() - d.get("at", 0) < 12 * 3600:
                    _BUVID.update(d)
                    _install_buvid()
                    return
            except Exception:
                pass
        try:
            body = fetch("https://api.bilibili.com/x/frontend/finger/spi",
                         {"Referer": "https://www.bilibili.com/"}, timeout=8)
            data = json.loads(body)["data"]
            _BUVID.update({"b3": data["b_3"], "b4": data["b_4"], "at": time.time()})
            _install_buvid()
            try:
                with open(BUVID_FILE, "w", encoding="utf-8") as f:
                    json.dump(_BUVID, f)
            except Exception:
                pass
        except Exception:
            pass


def bili_search(q, limit=24, page=1):
    ensure_buvid()

    def _bili_get(url, extra=None):
        extra = extra or {"Referer": "https://search.bilibili.com/",
                          "Origin": "https://search.bilibili.com"}
        try:
            return fetch(url, extra, timeout=8)
        except urllib.error.HTTPError as e:
            if e.code in (412, 403):
                ensure_buvid(force=True)
                time.sleep(0.5)
                return fetch(url, extra, timeout=8)
            raise

    # 先走不带签名的老搜索接口：实测最稳，签名版经常 code=0 但结果为空。
    plain = ("https://api.bilibili.com/x/web-interface/search/type"
             "?search_type=video&page=%d&keyword=" % page) + urllib.parse.quote(q)
    d = {}
    try:
        d = json.loads(_bili_get(plain))
    except Exception:
        d = {}
    if d.get("code") != 0 or not (d.get("data") or {}).get("result"):
        # 兜底：换 wbi 签名版
        mk = wbi_key()
        params = {"keyword": q, "search_type": "video", "page": page, "wts": int(time.time())}
        try:
            body = _bili_get(wbi_sign("https://api.bilibili.com/x/web-interface/wbi/search/type",
                                      params, mk))
            d2 = json.loads(body)
        except Exception:
            d2 = {}
        if d2.get("code") == 0 and (d2.get("data") or {}).get("result"):
            d = d2
    if d.get("code") != 0:
        raise RuntimeError(f"B站搜索返回 {d.get('code')} {d.get('message')}")
    out = []
    for it in (d.get("data") or {}).get("result") or []:
        title = strip_tags(it.get("title") or "")
        if not title:
            continue
        cover = it.get("pic") or ""
        if cover.startswith("//"):
            cover = "https:" + cover
        dur = it.get("duration") or ""
        if isinstance(dur, (int, float)):
            dur = f"{int(dur // 60):02d}:{int(dur % 60):02d}"
        out.append({
            "title": title,
            "bvid": it.get("bvid") or "",
            "cover": cover,
            "author": it.get("author") or "",
            "play": fmt_count(it.get("play")),
            "duration": dur,
            "pubdate": it.get("pubdate") or 0,
            "source": "B站",
            "desc": (it.get("description") or "").strip()[:90],
            "playable": bool(it.get("bvid")),
            "url": "https://www.bilibili.com/video/" + (it.get("bvid") or ""),
        })
        if len(out) >= limit:
            break
    return out


def bili_cid(bvid):
    hit = _BVIEW_CACHE.get(bvid)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    body = fetch("https://api.bilibili.com/x/web-interface/view?bvid=" + bvid,
                 {"Referer": "https://www.bilibili.com/"})
    d = json.loads(body)
    if d.get("code") != 0:
        raise RuntimeError(d.get("message") or "取不到视频信息")
    data = d["data"]
    info = {"cid": data["cid"], "title": data.get("title", ""),
            "cover": data.get("pic", ""), "owner": (data.get("owner") or {}).get("name", ""),
            "pages": len(data.get("pages") or [])}
    _BVIEW_CACHE[bvid] = (time.time(), info)
    if len(_BVIEW_CACHE) > 200:
        _BVIEW_CACHE.clear()
    return info


def bili_play(bvid, qn=80, page=1):
    """优先 durl（mp4 直链，浏览器原生能播）；拿不到就报错让前端提示去原站。"""
    info = bili_cid(bvid)
    cid = info["cid"]
    if info["pages"] > 1 and page > 1:
        body = fetch("https://api.bilibili.com/x/player/pagelist?bvid=" + bvid,
                     {"Referer": "https://www.bilibili.com/"})
        d = json.loads(body)
        pl = (d.get("data") or [])
        if page - 1 < len(pl):
            cid = pl[page - 1]["cid"]
    mk = wbi_key()
    params = {"bvid": bvid, "cid": cid, "qn": qn, "fnval": 1, "fnver": 0,
              "fourk": 0, "platform": "html5", "wts": int(time.time())}
    body = fetch(wbi_sign("https://api.bilibili.com/x/player/wbi/playurl", params, mk),
                 {"Referer": f"https://www.bilibili.com/video/{bvid}/"})
    d = json.loads(body)
    if d.get("code") != 0:
        raise RuntimeError(_bili_err(d.get("code"), d.get("message")))
    data = d.get("data") or {}
    durl = data.get("durl") or []
    if not durl:
        raise RuntimeError("这个视频没有可直接播放的流（多为付费/大会员内容）")
    qmap = {16: "360P", 32: "480P", 64: "720P", 80: "1080P", 112: "1080P+", 116: "1080P60"}
    return {
        "ok": True,
        "title": info["title"],
        "quality": qmap.get(data.get("quality"), str(data.get("quality"))),
        "accept": [qmap.get(k, str(k)) for k in (data.get("accept_quality") or [])],
        "mp4": durl[0]["url"],
        "backup": [x["url"] for x in durl[0].get("backup_url") or []][:2],
        "pages": info["pages"],
    }


def _bili_err(code, msg):
    if code == -10403:
        return "这个视频需要大会员或地区限制，站内播不了，点「去 B 站看」"
    if code == -404:
        return "视频不存在或已下架"
    return f"B站返回 {code}：{msg}"


# =============================================================== Bing

BING_URL = "https://cn.bing.com/search?q={q}&count=10&first={first}"


def bing_page(q, first=1):
    html_txt = fetch(BING_URL.format(q=urllib.parse.quote(q), first=first))
    ads = len(re.findall(r'class="b_ad[ "]', html_txt))
    blocks = re.split(r'<li class="b_algo', html_txt)[1:]
    items = []
    for b in blocks:
        m = re.search(r'<h2[^>]*>[\s\S]{0,500}?<a[^>]+href="([^"]+)"[^>]*>([\s\S]*?)</a>', b)
        if not m:
            m = re.search(r'<a[^>]+href="([^"]+)"[^>]*>([\s\S]*?)</a>', b)
        if not m:
            continue
        link = unwrap_link(m.group(1))
        title = strip_tags(m.group(2))
        if not link.startswith("http") or not title:
            continue
        desc = ""
        for pat in (r'<p[^>]*class="[^"]*b_lineclamp[^"]*"[^>]*>([\s\S]*?)</p>',
                    r'<div[^>]*class="[^"]*b_caption[^"]*"[^>]*>[\s\S]{0,300}?<p[^>]*>([\s\S]*?)</p>',
                    r'<p[^>]*>([\s\S]*?)</p>'):
            d = re.search(pat, b)
            if d:
                desc = strip_tags(d.group(1))
                break
        items.append({"title": title, "url": link, "desc": desc, "host": host_of(link)})
    items = [i for i in items if not re.search(r"(广告|推广|赞助)", i["title"])]
    return items, ads


def bing_web(q, first=1, limit=24):
    items, ads = bing_page(q, first)
    seen, out = set(), []
    for it in items:
        if it["url"] in seen:
            continue
        seen.add(it["url"])
        out.append(it)
    return out[:limit], ads


# =============================================================== 图片（复用已有必应图片抓取，统一成搜索栏字段）

def images_for_search(q, limit=40, timeout=4.2):
    """把已有的 bing_images（AI 卡片在用的那个）转成「图片」分类的统一结构：
        {title, thumbnail, original, page, type:"image", source}
      为什么不另写一套抓取：同一份 HTML 解析逻辑没必要存在两份，
      而且这次只抓清单 HTML（几百 KB），图片本体不进 Python 内存。
    """
    try:
        raw = bing_images(q, limit, timeout=timeout)
    except Exception:
        return []
    out = []
    for it in raw:
        u = it.get("url") or ""
        if not u.startswith("http"):
            continue
        out.append({
            "title": (it.get("title") or (q + " 相关图片"))[:80],
            "thumbnail": it.get("thumb") or u,
            "original": u,
            "page": it.get("page") or "",
            "type": "image",
            "source": it.get("host") or host_of(u) or "必应图片",
        })
    return out


# =============================================================== 豆瓣

def douban_suggest(q):
    body = fetch("https://movie.douban.com/j/subject_suggest?q=" + urllib.parse.quote(q),
                 {"Referer": "https://movie.douban.com/"}, timeout=7)
    out = []
    for it in json.loads(body)[:10]:
        if it.get("type") not in ("movie", "tv", "show"):
            continue
        img = (it.get("img") or "").replace("/s_ratio_poster/", "/m_ratio_poster/")
        out.append({
            "title": it.get("title") or "",
            "year": it.get("year") or "",
            "type": {"movie": "电影", "tv": "剧集", "show": "综艺"}.get(it.get("type"), "影视"),
            "cover": img,
            "url": "https://movie.douban.com/subject/" + str(it.get("id") or ""),
            "playable": False,
            "source": "豆瓣",
        })
    return out


# 泛词 → 豆瓣片单标签。豆瓣的 j/search_subjects 是按「标签」出片单的，
# 直接拿"中国"当 tag 电影能出片单、剧集出空，所以电影/剧集要分开试。
DOUBAN_TAG_MAP = {
    "中国": "华语", "国产": "华语", "国剧": "华语", "华语": "华语", "港台": "华语",
    "台湾": "华语", "香港": "华语", "大陆": "华语",
    "日本": "日本", "日剧": "日本", "韩国": "韩国", "韩剧": "韩国",
    "美国": "欧美", "欧美": "欧美", "英国": "欧美", "法国": "欧美",
    "电影": "热门", "电视剧": "热门", "剧集": "热门", "综艺": "热门", "动画": "动画",
}


def douban_tag(q, limit=12):
    """按标签拉豆瓣片单（LibreTV 用的就是这条接口）。
    泛词（中国/华语/日本…）能直接命中；具体的片名 tag 打不出来，就返回空，交给 suggest 管。"""
    tag = DOUBAN_TAG_MAP.get(q.strip(), q.strip())
    out, seen = [], set()
    for typ, label in (("movie", "电影"), ("tv", "剧集")):
        try:
            url = ("https://movie.douban.com/j/search_subjects?type=%s&tag=%s&sort=recommend"
                   "&page_limit=%d&page_start=0" % (typ, urllib.parse.quote(tag), limit))
            body = fetch(url, {"Referer": "https://movie.douban.com/",
                               "Accept": "application/json"}, timeout=6)
            for it in (json.loads(body).get("subjects") or []):
                title = (it.get("title") or "").strip()
                if not title or title in seen:
                    continue
                seen.add(title)
                cover = (it.get("cover") or "").replace("/s_ratio_poster/", "/m_ratio_poster/")
                rate = it.get("rate") or ""
                out.append({
                    "title": title,
                    "year": "",
                    "type": label,
                    "cover": cover,
                    "rate": rate,
                    "url": "https://movie.douban.com/subject/" + str(it.get("id") or ""),
                    "playable": False,
                    "source": "豆瓣片单",
                    "tag": tag,
                })
        except Exception:
            continue
    return out


# =============================================================== 采集源（Apple CMS）

_SRC_LOCK = threading.Lock()

# ---- 20 个固定采集源：写死在代码里，网页端、sources.json、订阅导入都动不了 ----
# 全部逐个实测可用（2026-11-29 复查：ac=videolist 均返回 20 条 JSON）。
# 结构：name 显示名 / api 接口地址 / from 播放源标识 / note 备注
FIXED_SOURCES = [
    {"name": "非凡资源", "api": "https://api.ffzyapi.com/api.php/provide/vod", "from": "ffm3u8", "note": "综合影视，片库大"},
    {"name": "极速资源", "api": "https://jszyapi.com/api.php/provide/vod", "from": "jsm3u8", "note": "更新快，热门剧多"},
    {"name": "豪华资源", "api": "https://hhzyapi.com/api.php/provide/vod", "from": "hhm3u8", "note": "画质偏清"},
    {"name": "360资源", "api": "https://360zy.com/api.php/provide/vod", "from": "360zy", "note": "老站，条目稳"},
    {"name": "百度资源", "api": "https://api.apibdzy.com/api.php/provide/vod", "from": "dbm3u8", "note": "资源齐全"},
    {"name": "无尽资源", "api": "https://api.wujinapi.com/api.php/provide/vod", "from": "wjm3u8", "note": "含体育赛事"},
    {"name": "光速资源", "api": "https://api.guangsuapi.com/api.php/provide/vod", "from": "gsm3u8", "note": "体育直播录像多"},
    {"name": "红牛资源", "api": "https://www.hongniuzy2.com/api.php/provide/vod", "from": "hnm3u8", "note": "更新及时"},
    {"name": "魔都资源", "api": "https://caiji.moduapi.cc/api.php/provide/vod", "from": "modum3u8", "note": "综合影视"},
    {"name": "金鹰资源", "api": "https://jinyingzy.com/api.php/provide/vod", "from": "jinyingm3u8", "note": "国产剧较全"},
    {"name": "天涯资源", "api": "https://tyyszy.com/api.php/provide/vod", "from": "tym3u8", "note": "冷门片有惊喜"},
    {"name": "iQiyi资源", "api": "https://www.iqiyizyapi.com/api.php/provide/vod", "from": "iqym3u8", "note": "爱奇艺风格片库"},
    {"name": "最大资源", "api": "https://api.zuidapi.com/api.php/provide/vod", "from": "zuidam3u8", "note": "老牌综合站"},
    {"name": "魔都备用", "api": "https://www.mdzyapi.com/api.php/provide/vod", "from": "modum3u8", "note": "魔都二号入口"},
    {"name": "无尽备用", "api": "https://api.wujinapi.me/api.php/provide/vod", "from": "wjm3u8", "note": "无尽二号入口"},
    {"name": "非凡线路", "api": "http://ffzy5.tv/api.php/provide/vod", "from": "ffm3u8", "note": "非凡换域名备用"},
    {"name": "非凡·优化", "api": "http://api.ffzyapi.com/api.php/provide/vod/from/ffm3u8/", "from": "ffm3u8", "note": "只回 m3u8，返回更小"},
    {"name": "极速·优化", "api": "https://jszyapi.com/api.php/provide/vod/from/jsm3u8/", "from": "jsm3u8", "note": "只回 m3u8，返回更小"},
    {"name": "豪华·优化", "api": "https://hhzyapi.com/api.php/provide/vod/from/hhm3u8/", "from": "hhm3u8", "note": "只回 m3u8，返回更小"},
    {"name": "360·优化", "api": "https://360zy.com/api.php/provide/vod/from/360zy/", "from": "360zy", "note": "只回 m3u8，返回更小"},
]
FIXED_COUNT = len(FIXED_SOURCES)


def fixed_sources():
    """返回固定源的副本，全部打上 locked，前端只能看不能改。"""
    out = []
    for s in FIXED_SOURCES:
        d = dict(s)
        d.update({"enabled": True, "locked": True})
        out.append(d)
    return out


def _fixed_apis():
    return {s["api"].rstrip("/") for s in FIXED_SOURCES}


def load_sources():
    """固定 20 源 + 用户自己加的源。用户源里跟固定源撞地址的一律丢掉。"""
    fixed = fixed_sources()
    user = []
    if os.path.exists(SOURCES_FILE):
        try:
            with open(SOURCES_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f).get("sources", [])
            blocked = _fixed_apis()
            for s in raw:
                if not isinstance(s, dict):
                    continue
                api = (s.get("api") or "").strip()
                if not api.startswith("http"):
                    continue
                if api.rstrip("/") in blocked:      # 想顶替固定源？直接忽略
                    continue
                if any(s.get("name") == f["name"] for f in FIXED_SOURCES):
                    continue
                user.append({"name": (s.get("name") or host_of(api))[:24],
                             "api": api, "enabled": bool(s.get("enabled", True))})
        except Exception:
            user = []
    return fixed + user[:20]


def save_sources(sources):
    """只把用户源写盘，固定源不落盘，避免被删/被改。"""
    blocked = _fixed_apis()
    clean = []
    for s in sources:
        api = (s.get("api") or "").strip()
        if not api.startswith("http") or api.rstrip("/") in blocked:
            continue
        if any(s.get("name") == f["name"] for f in FIXED_SOURCES):
            continue
        clean.append({"name": (s.get("name") or host_of(api))[:24],
                      "api": api, "enabled": bool(s.get("enabled", True))})
    with _SRC_LOCK:
        with open(SOURCES_FILE, "w", encoding="utf-8") as f:
            json.dump({"sources": clean}, f, ensure_ascii=False, indent=2)
    return clean


PAN_HOSTS = ("pan.baidu.com", "pan.quark.cn", "aliyundrive.com", "alipan.com",
             "cloud.189.cn", "115.com/s/", "123pan.com", "weiyun.com")
SITE_HOSTS = ("v.qq.com", "iqiyi.com", "youku.com", "mgtv.com", "bilibili.com")


def classify_play_url(url):
    """给一条播放地址定类型，前端据此选播放器，避免把网页塞进 <video>。
    type: mp4 / hls / iframe / pan / none"""
    u = (url or "").strip()
    if not u:
        return {"type": "none", "format": "", "url": ""}
    low = u.lower()
    path = low.split("?")[0].split("#")[0]
    if path.endswith(".m3u8") or "m3u8" in low:
        return {"type": "hls", "format": "m3u8", "url": u}
    if path.endswith((".mp4", ".m4v", ".mov", ".webm")):
        return {"type": "mp4", "format": path.rsplit(".", 1)[-1], "url": u}
    if any(h in low for h in PAN_HOSTS):
        return {"type": "pan", "format": "page", "url": u}
    if any(h in low for h in SITE_HOSTS):
        return {"type": "iframe", "format": "site", "url": u}
    # 其余（.html / /play/xxx 分享页 / 未知）统一交给 iframe
    return {"type": "iframe", "format": "page", "url": u}


def _title_from_url(u):
    """从播放地址里猜标题：/xxx/繁花-01/index.m3u8 → 「繁花-01」；
    index.m3u8 这种占位名就往上取一级目录，取不到就返回空串（不硬凑）"""
    try:
        p = urllib.parse.urlsplit(u or "")
        path = p.path.rstrip("/")
        name = urllib.parse.unquote(os.path.basename(path))
        name = re.sub(r"\.(m3u8|mp4|m4v|ts|flv|mkv)$", "", name, flags=re.I).strip()
        if name.lower() in ("", "index", "play", "video", "hls", "master", "main", "list"):
            name = urllib.parse.unquote(os.path.basename(os.path.dirname(path)))
        return re.sub(r"[\s_]+", " ", name).strip()[:80]
    except Exception:
        return ""


def normalize_video_item(v):
    """统一卡片字段：title / cover / duration。
    原则是只补结构、不编造内容——猜不出标题就写明确的占位文案，绝不假装是真名。"""
    src = (v.get("source") or "采集源").strip()
    title = strip_tags(str(v.get("title") or v.get("name") or "")).strip()
    if not title:
        eps = v.get("eps") or []
        url = (eps[0].get("url") if eps else "") or v.get("url") or ""
        title = _title_from_url(url)
    if not title:
        title = "来自【%s】的视频" % src

    cover = str(v.get("cover") or v.get("pic") or "").strip()
    if cover and not cover.startswith(("http://", "https://", "//")):
        cover = ""                       # 相对路径或坏串直接丢掉，交给前端渐变兜底
    out = dict(v)
    out.update({
        "title": title[:120],
        "cover": cover or None,          # 明确给 null，前端判断 null 就走渐变封面
        "duration": str(v.get("duration") or "").strip(),
        "source": src,
        "author": str(v.get("author") or "").strip(),
        "note": str(v.get("note") or "").strip(),
    })
    return out


def _split_eps(play_raw):
    """Apple CMS 的 play_url 形如「第01集$http://a.m3u8#第02集$http://b.m3u8」，
    多条线路之间用 $$$ 分隔。很多源的「线路一」是分享网页（/play/xxx），
    「线路二」才是真 m3u8 —— 所以按「直链数量」排序，只取最优的一条线路。"""
    if not play_raw:
        return []
    groups = [g.strip() for g in play_raw.strip().split("$$$") if g.strip()]

    def direct_score(g):
        n = 0
        for seg in g.split("#"):
            info = classify_play_url(seg.split("$", 1)[-1])
            if info["type"] in ("hls", "mp4"):
                n += 1
        return n

    if len(groups) > 1:
        groups.sort(key=direct_score, reverse=True)

    eps = []
    for seg in groups[0].split("#"):
        seg = seg.strip()
        if not seg:
            continue
        if "$" in seg:
            label, url = seg.split("$", 1)
        else:
            label, url = "", seg
        url = url.strip()
        if not url.startswith("http"):
            continue
        info = classify_play_url(url)
        eps.append({"label": label.strip() or ("第%d集" % (len(eps) + 1)),
                    "url": url, "type": info["type"], "format": info["format"]})
    return eps


def _xml_videos(text):
    text = text.strip()
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    root = ET.fromstring(text)
    out = []
    for v in root.iter("video"):
        def g(tag):
            e = v.find(tag)
            return (e.text or "").strip() if e is not None and e.text else ""
        play_raw = g("play_url") or g("vod_play_url")
        eps = _split_eps(play_raw)
        out.append({
            "id": g("id") or g("vod_id"),
            "name": g("name") or g("vod_name"),
            "pic": g("pic") or g("vod_pic"),
            "year": g("year"), "area": g("area"), "type": g("type"),
            "note": g("note") or g("vod_remarks"),
            "des": g("des") or g("vod_content"),
            "eps": eps,
        })
    return out


def cms_one(src, q, limit=14):
    base = src["api"]
    sep = "&" if "?" in base else "?"
    url = f"{base}{sep}ac=videolist&wd={urllib.parse.quote(q)}&pg=1"
    text = fetch(url, timeout=5.8)
    if text.lstrip().startswith("{"):
        d = json.loads(text)
        lst = d.get("list") or []
        out = []
        for v in lst[:limit]:
            eps = _split_eps(v.get("vod_play_url") or "")
            out.append({
                "id": str(v.get("vod_id")), "name": v.get("vod_name"),
                "pic": v.get("vod_pic"), "year": v.get("vod_year"),
                "area": v.get("vod_area"), "type": v.get("vod_type"),
                "note": v.get("vod_remarks"), "des": (v.get("vod_content") or "")[:120],
                "eps": eps,
            })
    else:
        out = _xml_videos(text)[:limit]
    for v in out:
        v["source"] = src.get("name") or host_of(base)
        v["playable"] = bool(v["eps"])
        v["url"] = None
        v["_src"] = src.get("name") or host_of(base)
    return out


def cms_search(q):
    """并发打到所有源（固定 20 个 + 用户源），4 秒拿不到就先出已到的结果，不拖慢整页。"""
    s = [x for x in load_sources() if x.get("enabled", True)]
    if not s:
        return [], []
    items, fails = [], []
    ex = ThreadPoolExecutor(max_workers=20)
    futs = {ex.submit(cms_one, src, q): src for src in s}
    try:
        for f in as_completed(futs, timeout=6.0):
            src = futs[f]
            try:
                items.extend(f.result())
            except Exception as e:
                fails.append("%s(%s)" % (src.get("name") or "源", type(e).__name__))
    except Exception:
        for f, src in futs.items():
            if not f.done():
                fails.append("%s(超时)" % (src.get("name") or "源"))
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    # 同一个片子在多个镜像源里重复，按片名去重，先到的优先
    seen, uniq = set(), []
    for it in items:
        key = re.sub(r"[\s·:：\-—\(\)（）\[\]【】]", "", (it.get("name") or ""))[:40]
        if key and key in seen:
            continue
        seen.add(key)
        uniq.append(it)

    # 片名里真含关键词的排前面，免得镜像源塞一堆无关条目压住正主
    toks = [t for t in re.split(r"[\s,，。\+]+", q or "") if len(t) >= 2]
    main = max(toks, key=len) if toks else (q or "")

    def rank(it):
        n = re.sub(r"[\s·:：\-—\(\)（）\[\]【】]", "", it.get("name") or "")
        if main and main in n:
            return 0
        if toks and sum(1 for t in toks if t[:2] in n) >= 2:
            return 1
        return 2

    uniq.sort(key=rank)
    return uniq, fails


# ---- 单片「站内找源」：豆瓣片单里的片子点开时，按片名去几个快源里捞可播地址 ----

FAST_FIND_SOURCES = ("无尽资源", "豪华资源", "最大资源", "360资源", "百度资源", "红牛资源", "魔都资源", "金鹰资源")


def _norm_title(s):
    return re.sub(r"[\s·:：\-—\(\)（）\[\]【】,，.。!！?？]", "", (s or "")).lower()


def _cms_find_do(title, timeout=3.0):
    """只打 8 个快源，2~3 秒内出结果；按片名相似度挑最像的那条，宁缺毋滥。"""
    srcs = [s for s in load_sources() if s.get("enabled", True) and s.get("name") in FAST_FIND_SOURCES]
    if not srcs:
        srcs = [s for s in load_sources() if s.get("enabled", True)][:8]
    key = _norm_title(title)
    short = len(key) <= 3          # 极短片名（如“DB”）只认完全相等，免得配到完全无关的片子
    best = None
    ex = ThreadPoolExecutor(max_workers=max(4, len(srcs)))
    futs = {ex.submit(cms_one, src, title, 10): src for src in srcs}
    try:
        for f in as_completed(futs, timeout=timeout):
            try:
                items = f.result()
            except Exception:
                continue
            for it in items:
                name = (it.get("name") or "").strip()
                if not name or not it.get("eps"):
                    continue
                nk = _norm_title(name)
                if short:
                    if nk != key:
                        continue
                    ratio = 1.0
                else:
                    ratio = difflib.SequenceMatcher(None, key, nk).ratio()
                    if nk == key or (key in nk and len(nk) - len(key) <= 8):
                        ratio = max(ratio, 0.95)     # 完整包含且长度接近，算命中
                    elif key[:4] in nk:
                        ratio = max(ratio, 0.8)
                if best is None or ratio > best[0]:
                    best = (ratio, it)
    except Exception:
        pass
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    if not best or best[0] < 0.66:
        return {"ok": False, "error": "站内没有找到「%s」的可播资源" % title}
    ratio, it = best
    return {"ok": True, "ratio": round(ratio, 2), "title": it.get("name"),
            "id": it.get("id"), "source": it.get("_src") or it.get("source"),
            "eps": it.get("eps") or []}


def cms_find(title, timeout=3.0):
    """带缓存：同一部片子 30 分钟内不重复捞。"""
    t = (title or "").strip()
    if not t:
        return {"ok": False, "error": "标题为空"}
    return cached("cf:" + t, 1800, lambda: _cms_find_do(t, timeout))


# =============================================================== 站点推荐

_SITES = {"data": None, "at": 0}


DEFAULT_HOT = ["剪辑教程", "流浪地球", "Java 面试题", "PPT 模板", "考研数学", "长沙美食", "Python 爬虫", "AI 绘画"]


def load_hot():
    """热搜词由 update_daily.py 每天写一次；没更新过就回退到内置常用词。"""
    try:
        with open(HOT_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        words = [w for w in (d.get("words") or []) if isinstance(w, str) and w.strip()]
        at = d.get("at") or ""
        stale = False
        if at:
            try:
                stale = time.time() - time.mktime(time.strptime(at, "%Y-%m-%d %H:%M")) > 48 * 3600
            except Exception:
                stale = False
        if words:
            return {"words": words, "at": at, "stale": stale, "source": d.get("source") or "local"}
    except Exception:
        pass
    return {"words": DEFAULT_HOT, "at": "", "stale": False, "source": "builtin"}


def load_sites():
    if _SITES["data"] and time.time() - _SITES["at"] < 30:
        return _SITES["data"]
    with open(SITES_FILE, "r", encoding="utf-8") as f:
        _SITES["data"] = json.load(f)
    _SITES["at"] = time.time()
    return _SITES["data"]


def classify(q):
    data = load_sites()
    qlow = q.lower()
    scored = []
    for g in data["groups"]:
        score = 0
        for kw in g["kw"]:
            k = kw.lower()
            if not k:
                continue
            if re.search(r"[a-z0-9]", k):
                # 英文/数字关键词按“独立词”匹配，避免 ai 命中 said、go 命中 google
                if re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", qlow):
                    score += 2
            elif k in qlow:
                score += 2 if len(k) >= 3 else 1
        if score:
            scored.append((score, g["id"], g["name"]))
    scored.sort(key=lambda x: -x[0])
    return [{"id": i, "name": n, "score": s} for s, i, n in scored]


# =========================================================== 官网下载直达
SOFTWARE_FILE = os.path.join(RES_DIR, "software.json")
_SW = {"at": 0, "items": []}
_DL_WORDS = ("下载", "安装", "官网", "客户端", "最新版", "免费", "download", "setup", "install", "exe", "安装包")


def load_software():
    if _SW["items"] and time.time() - _SW["at"] < 30:
        return _SW["items"]
    try:
        with open(SOFTWARE_FILE, encoding="utf-8") as f:
            items = (json.load(f) or {}).get("items") or []
    except Exception:
        items = []
    _SW.update({"at": time.time(), "items": items})
    return items


def _alias_hit(text, alias):
    a = (alias or "").lower().strip()
    if not a:
        return False
    if re.search(r"[a-z0-9]", a):
        return re.search(r"(?<![a-z0-9])" + re.escape(a) + r"(?![a-z0-9])", text) is not None
    return a in text


def match_software(q, limit=3):
    """命中内置的「软件 ↔ 官网下载页」表就返回直达卡片。"""
    text = (q or "").lower()
    compact = text.replace(" ", "")
    wants_dl = any(w in text for w in _DL_WORDS)
    out = []
    for it in load_software():
        best = 0
        for n in [it.get("name") or ""] + list(it.get("aliases") or []):
            if not n:
                continue
            if compact == n.lower().replace(" ", ""):
                best = max(best, 4)
            elif _alias_hit(compact, n):
                best = max(best, 2)
        if best:
            out.append({"name": it["name"], "url": it["url"], "note": it.get("note", ""),
                        "official": True, "intent_download": wants_dl,
                        "_s": best + (2 if wants_dl else 0)})
    out.sort(key=lambda x: -x["_s"])
    for x in out:
        x.pop("_s", None)
    return out[:limit]


# =========================================================== 语音转文字
# 本机离线识别：faster-whisper 的 small 模型（int8 CPU），首次用到时加载并常驻。
def _asr_dir():
    """模型目录：先找 exe/脚本同级的 models，再找同级「纯净搜索」目录下的 models。

    exe 版不把这 464MB 打进包里（onefile 每次启动解包会慢到不可用），
    而是复用语音版那份模型，零复制。
    """
    cands = [os.path.join(BASE_DIR, "models")]
    for sub in ("纯净搜索", "PureSearch"):
        cands.append(os.path.join(BASE_DIR, sub, "models"))
    for d in cands:
        try:
            if os.path.isdir(d) and any(e.startswith("models--") for e in os.listdir(d)):
                return d
        except Exception:
            pass
    if getattr(sys, "frozen", False):
        return cands[0]
    # 源码运行时允许回落到 HuggingFace 缓存
    return cands[0]


ASR_DIR = _asr_dir()
ASR_MODEL = os.environ.get("PS_ASR_MODEL", "small")   # 显存/内存紧张时可 PS_ASR_MODEL=base
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")  # 国内可达的模型镜像
_ASR = {"model": None, "lock": threading.Lock(), "err": ""}


def asr_available():
    # exe 版没有随包模型时不自动去下载 460MB，静默降级
    if getattr(sys, "frozen", False) and not os.path.isdir(ASR_DIR):
        return False
    try:
        import faster_whisper  # noqa: F401
        return True
    except Exception:
        return False


def _asr_model():
    if _ASR["model"] is not None:
        return _ASR["model"]
    with _ASR["lock"]:
        if _ASR["model"] is None:
            from faster_whisper import WhisperModel
            try:
                _ASR["model"] = WhisperModel(ASR_MODEL, device="cpu", compute_type="int8",
                                             download_root=ASR_DIR)
                _ASR["err"] = ""
            except Exception as e:
                # 模型文件下坏了（model.bin / config.json 被写成一堆 0 字节）时，
                # 把底层那句 "Invalid string length in model.bin" 翻译成人话
                _ASR["err"] = "%s" % e
                raise RuntimeError("语音模型文件损坏，需要重新下载 %s（%s）" % (ASR_MODEL, e))
    return _ASR["model"]


def _wav_to_array(path):
    """把 16bit PCM wav 读成 float32 数组（绕过 faster-whisper 对 av 版本的要求）。"""
    import wave
    import numpy as np
    with wave.open(path, "rb") as w:
        ch, sr, width = w.getnchannels(), w.getframerate(), w.getsampwidth()
        frames = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError("只支持 16bit PCM 音频")
    arr = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        arr = arr.reshape(-1, ch).mean(axis=1).astype(np.float32)
    if sr != 16000:
        idx = np.linspace(0, len(arr) - 1, int(len(arr) * 16000 / sr))
        arr = np.interp(idx, np.arange(len(arr)), arr).astype(np.float32)
    return arr


def asr_text(wav_bytes):
    if not wav_bytes:
        raise ValueError("没有收到音频")
    if len(wav_bytes) > 16 * 1024 * 1024:
        raise ValueError("录音太长，请控制在 60 秒内")
    if not asr_available():
        raise RuntimeError("本机没装语音识别库：pip install faster-whisper")
    fp = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False, dir=BASE_DIR) as f:
            f.write(wav_bytes)
            fp = f.name
        audio = _wav_to_array(fp)
        if len(audio) < 16000 * 0.3:
            raise ValueError("录音太短")
        model = _asr_model()
        segs, info = model.transcribe(audio, language="zh", beam_size=3,
                                      initial_prompt="以下是简体中文普通话的句子。",
                                      vad_filter=True, condition_on_previous_text=False)
        text = "".join(s.text for s in segs).strip()
        try:
            from zhconv import convert as _zh
            text = _zh(text, "zh-cn")   # whisper 偶尔吐繁体，统一转简体
        except Exception:
            pass
        text = text.strip().rstrip("。，、．.,!！?？；;")
        return {"ok": True, "text": text, "lang": info.language,
                "sec": round(len(audio) / 16000, 1), "model": "faster-whisper-small-int8"}
    finally:
        if fp and os.path.exists(fp):
            try:
                os.remove(fp)
            except Exception:
                pass


# =========================================================== 加载更多
MORE_MAX = {"video": 6, "web": 4}

def more_results(q, kind, page):
    """加载更多：视频翻 B 站第 N 页，网页翻必应第 N 页。翻到头给原站链接。"""
    try:
        page = max(2, min(int(page or 2), MORE_MAX.get(kind, 4)))
    except Exception:
        page = 2
    if kind == "web":
        got = cached("w2:%s:%d" % (q, page), 300, lambda: bing_web(q, (page - 1) * 10 + 1))
        items, ads = got if isinstance(got, tuple) else (got, 0)
        return {"type": "web", "page": page, "items": items, "ads_filtered": ads,
                "has_more": len(items) >= 8 and page < MORE_MAX["web"],
                "more_url": "https://cn.bing.com/search?q=" + urllib.parse.quote(q) + "&count=50"}
    items = cached("v2:%s:%d" % (q, page), 900, lambda: bili_search(q, 24, page))
    return {"type": "video", "page": page, "items": items,
            "has_more": len(items) >= 15 and page < MORE_MAX["video"],
            "more_url": "https://search.bilibili.com/all?keyword=" + urllib.parse.quote(q)}


def match_sites(q, groups_hit, limit=9):
    data = load_sites()
    by_id = {g["id"]: g for g in data["groups"]}
    chosen = [by_id[g["id"]] for g in groups_hit[:2] if g["id"] in by_id]
    if not chosen:
        fb = data.get("fallback_group", "general")
        chosen = [by_id[fb]] if fb in by_id else [data["groups"][0]]
    out, seen = [], set()
    for g in chosen:
        for s in g["sites"]:
            if s["name"] in seen:
                continue
            seen.add(s["name"])
            sp = urllib.parse.urlsplit(s["search"])
            host = sp.netloc
            # 搜索子域要还原成站本身：search.bilibili.com → www.bilibili.com
            for pre in ("search.", "so.", "s.", "www.m.", "m."):
                if host.startswith(pre):
                    host = host[len(pre):]
                    break
            if not host.startswith("www."):
                host = "www." + host
            out.append({"name": s["name"], "tag": s.get("tag", ""), "desc": s.get("desc", ""),
                        "group": g["name"],
                        # 搜：带当前关键词冲进该站搜索页；去首页：回这个站本身
                        "url": s["search"].replace("{q}", urllib.parse.quote(q)),
                        "home": "%s://%s/" % (sp.scheme or "https", host)})
    return out[:limit]


try:                                    # 本地站点库（sites.db）可选，缺了也不影响主流程
    import ps_pool as _PS
except Exception:
    _PS = None

# 万能入口：拿不到具体站点时，至少让用户能带着词冲进这些常用站的搜索结果。
# 全部是真实站点 + 真实搜索地址，不是编出来的"相关网站"。
UNIVERSAL_ENTRIES = [
    ("百度百科", "https://baike.baidu.com/search/word?word={q}", "词条解释与背景资料"),
    ("维基百科", "https://zh.wikipedia.org/w/index.php?search={q}", "中英文百科条目"),
    ("知乎", "https://www.zhihu.com/search?type=content&q={q}", "问答与经验帖"),
    ("微博", "https://s.weibo.com/weibo?q={q}", "实时讨论与热搜"),
    ("豆瓣", "https://www.douban.com/search?q={q}", "影评书评与讨论"),
    ("哔哩哔哩", "https://search.bilibili.com/all?keyword={q}", "视频与 UP 主内容"),
    ("小红书", "https://www.xiaohongshu.com/search_result?keyword={q}", "种草笔记与实测"),
    ("CSDN", "https://so.csdn.net/so/search?q={q}", "技术文章与代码片段"),
    ("什么值得买", "https://search.smzdm.com/?c=home&s={q}", "商品评测与比价"),
    ("淘宝", "https://s.taobao.com/search?q={q}", "商品与价格"),
]


def site_search(q, groups_hit, web_items=None, official_items=None, limit=12):
    """
    「网站」分类不再只靠静态目录的 4 条。四层合流，按 host 去重：
      1) 静态站点目录 match_sites（带当前词冲站内搜索，最能直接解决问题）
      2) 本地 SQLite 站点库（离线、可覆盖泛词，如"中国"→中国政府网/中国知网…）
      3) 网页检索结果里的「首页型」URL（真搜出来的站点，不是编的）
      4) 「词+官网」那次检索的产物（和主搜索并发跑，不额外占时间）
    最后仍不足 8 条时，用常用站点的搜索入口兜满，保证这个 tab 永远不空档。
    每条都带 direct 标记：direct=True 表示 url 就是站点主页，前端按钮显示「打开站点」。
    """
    out, seen = [], set()

    def push(name, tag, desc, url, home, direct=False, weight=0):
        h = host_of(home or url)
        if not h or h in seen:
            return
        seen.add(h)
        out.append({"name": (name or h)[:40], "tag": tag, "desc": (desc or "")[:80],
                    "url": url, "home": home or url, "direct": direct, "_w": weight})

    # ① 静态目录
    for s in match_sites(q, groups_hit, limit=9):
        push(s["name"], s.get("tag") or "目录", s.get("desc"), s["url"], s["home"], False, 30)

    # ② 本地站点库（命中"中国"这类泛词时最有用）
    if _PS is not None:
        try:
            for it in _PS.search_sites(q, limit=6):
                push(it["title"], "官方站点", it["desc"], it["url"], it["url"], True, 20)
        except Exception:
            pass

    # ③ 网页结果里的首页型站点
    for w in (web_items or []):
        u = w.get("url") or ""
        try:
            sp = urllib.parse.urlsplit(u)
        except Exception:
            continue
        path = sp.path or "/"
        if len(path.strip("/")) > 2:            # 文章/详情页不算站点
            continue
        host = sp.netloc
        if not host or host in seen:
            continue
        push(host.replace("www.", ""), "检索命中", w.get("desc") or "",
             u, "%s://%s/" % (sp.scheme or "https", host), True, 10)

    # ④ 「词+官网」那次检索的产物（由 do_search 并发跑，这里只做合流，不额外花时间）
    for w in (official_items or []):
        u = w.get("url") or ""
        try:
            sp = urllib.parse.urlsplit(u)
        except Exception:
            continue
        path = sp.path or "/"
        if len(path.strip("/")) > 6:           # 官网栏目页可留，长文章不要
            continue
        host = sp.netloc
        if not host or host in seen:
            continue
        title = strip_tags(w.get("title") or "")
        title = re.split(r"[_|｜\-–]", title)[0].strip() or host.replace("www.", "")
        push(title, "官网", w.get("desc") or "",
             u, "%s://%s/" % (sp.scheme or "https", host), True, 8)

    # ⑤ 兜底到底：常用站点的搜索入口（永远不空档，且点进去就是真实搜索结果）
    if len(out) < 8:
        for name, tpl, desc in UNIVERSAL_ENTRIES:
            if len(out) >= 10:
                break
            sp = urllib.parse.urlsplit(tpl.replace("{q}", urllib.parse.quote(q)))
            push(name, "常用入口", desc, tpl.replace("{q}", urllib.parse.quote(q)),
                 "%s://%s/" % (sp.scheme or "https", sp.netloc), False, 5)

    out.sort(key=lambda x: -x.get("_w", 0))
    for it in out:
        it.pop("_w", None)
    return out[:limit]


# =============================================================== 登录

_AUTH = {"cookies": {}, "uname": "", "uid": 0, "at": 0}
_QR = {}
_AUTH_LOCK = threading.Lock()


def load_auth():
    if not os.path.exists(AUTH_FILE):
        return
    try:
        with open(AUTH_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        _AUTH.update(d)
        for k, v in (d.get("cookies") or {}).items():
            ck = http.cookiejar.Cookie(
                version=0, name=k, value=v, port=None, port_specified=False,
                domain=".bilibili.com", domain_specified=True, domain_initial_dot=True,
                path="/", path_specified=True, secure=False, expires=None,
                discard=False, comment=None, comment_url=None, rest={}, rfc2109=False)
            COOKIE_JAR.set_cookie(ck)
    except Exception:
        pass


def save_auth():
    with _AUTH_LOCK:
        with open(AUTH_FILE, "w", encoding="utf-8") as f:
            json.dump(_AUTH, f, ensure_ascii=False, indent=2)


def qr_generate():
    body = fetch("https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
                 {"Referer": "https://www.bilibili.com/"})
    d = json.loads(body)
    if d.get("code") != 0:
        raise RuntimeError(d.get("message") or "二维码生成失败")
    data = d["data"]
    _QR[data["qrcode_key"]] = time.time()
    return {"key": data["qrcode_key"], "url": data["url"]}


def qr_poll(key):
    body = fetch("https://passport.bilibili.com/x/passport-login/web/qrcode/poll?qrcode_key="
                 + urllib.parse.quote(key), {"Referer": "https://www.bilibili.com/"})
    d = json.loads(body)
    code = ((d.get("data") or {}).get("code"))
    msg = {86101: "等待扫码", 86090: "已扫码，请在手机上确认", 86038: "二维码已失效", 0: "登录成功"}
    if code != 0:
        return {"ok": False, "code": code, "msg": msg.get(code, "未知状态")}

    cookies = {}
    for ck in COOKIE_JAR:
        if "bilibili" in ck.domain:
            cookies[ck.name] = ck.value
    _AUTH["cookies"] = cookies
    _AUTH["at"] = int(time.time())
    try:
        nav = json.loads(fetch("https://api.bilibili.com/x/web-interface/nav",
                               {"Referer": "https://www.bilibili.com/"}))
        if nav.get("code") == 0:
            data = nav.get("data") or {}
            _AUTH["uname"] = data.get("uname") or ""
            _AUTH["uid"] = data.get("mid") or 0
    except Exception:
        pass
    save_auth()
    return {"ok": True, "code": 0, "msg": "登录成功",
            "uname": _AUTH["uname"], "uid": _AUTH["uid"]}


def auth_status():
    logged = bool(_AUTH.get("cookies"))
    if logged:
        try:
            nav = json.loads(fetch("https://api.bilibili.com/x/web-interface/nav",
                                   {"Referer": "https://www.bilibili.com/"}))
            if nav.get("code") == 0:
                d = nav.get("data") or {}
                _AUTH["uname"] = d.get("uname") or _AUTH["uname"]
                _AUTH["uid"] = d.get("mid") or _AUTH["uid"]
                logged = bool(d.get("isLogin"))
                if not logged:
                    _AUTH["cookies"] = {}
                    save_auth()
        except Exception:
            pass
    return {"logged": logged, "uname": _AUTH.get("uname") or "", "uid": _AUTH.get("uid") or 0}


# =============================================================== 搜索聚合

_CACHE = {}
_CK = threading.Lock()


def _cache_evict():
    """清掉过期的，再按最久未更新淘汰，避免 _CACHE 无限膨胀。"""
    now = time.time()
    dead = [k for k, e in _CACHE.items() if now - e[0] > 3600]
    for k in dead:
        _CACHE.pop(k, None)
    if len(_CACHE) > 200:
        for k in sorted(_CACHE, key=lambda x: _CACHE[x][0])[: len(_CACHE) - 150]:
            _CACHE.pop(k, None)


def cached(key, ttl, fn):
    with _CK:
        hit = _CACHE.get(key)
        if hit and time.time() - hit[0] < (hit[2] if len(hit) > 2 else ttl):
            return hit[1]
    v = fn()
    try:
        size = len(v[0]) if isinstance(v, tuple) else len(v)
    except Exception:
        size = 1
    # 空结果只短存 60 秒：既不会把风控/超时的失败状态钉死一整个 TTL，
    # 也不至于同一关键词每敲一次都重新打远端。
    use_ttl = ttl if size else min(ttl, 60)
    with _CK:
        _CACHE[key] = (time.time(), v, use_ttl)
        _cache_evict()
    return v


def safe(fn, *a, **kw):
    try:
        return fn(*a, **kw), None
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


# 每个源独立的等待上限：慢的源直接放弃，不拖累整页返回
JOB_TIMEOUT = {"web": 4.0, "video": 4.5, "film": 2.5, "film2": 3.0, "sitex": 4.0, "cms": 6.2, "img": 3.5}


def _qgrams(q):
    """中文取 2 字片段，英文/数字整词匹配（避免 ai 这种碎片到处命中）。"""
    parts = [p for p in re.split(r"\s+", (q or "").strip().lower()) if p]
    out = []
    for p in parts:
        if re.search(r"[\u4e00-\u9fff]", p):
            out += [p] if len(p) <= 2 else [p[i:i + 2] for i in range(len(p) - 1)]
        else:
            out.append(p)
    return out


def relevance_note(q, videos, web):
    """搜索站对不认识的关键词会塞热门内容，这里给个“相关性低”的提示。"""
    grams = _qgrams(q)
    titles = [v.get("title") or "" for v in videos] + [w.get("title") or "" for w in web]
    if not grams or len(titles) < 5:
        return None
    good = sum(1 for t in titles if any(g in t.lower() for g in grams))
    if good / len(titles) < 0.12:
        return "没搜到与「%s」直接相关的内容，下面是搜索站返回的相近 / 热门结果，换个更具体的词会更准" % q
    return None


def do_search(q, tab="all"):
    t0 = time.time()
    intent = classify(q)
    ids = {i["id"] for i in intent}
    wants_tech = "tech" in ids
    has_sources = any(s.get("enabled", True) for s in load_sources())

    jobs = {"web": lambda: cached("w:" + q, 300, lambda: bing_web(q)),
            "video": lambda: cached("v:" + q, 900, lambda: bili_search(q)),
            "film": lambda: cached("f:" + q, 1800, lambda: douban_suggest(q)),
            # 豆瓣片单：泛词（中国/华语/日本…）靠它出结果，suggest 那路对泛词是空的
            "film2": lambda: cached("ft:" + q, 1800, lambda: douban_tag(q)),
            # 「词+官网」检索：专门给网站栏找官网，和上面几路并发，不额外占时间
            "sitex": lambda: cached("sx:" + q, 900, lambda: bing_web(q + " 官网", 1, 12)),
            # 图片：只拉必应的图片清单 HTML（不是图片本体），体量在几百 KB 级
            "img": lambda: cached("i:" + q, 600, lambda: images_for_search(q))}
    # GitHub 的接口在国内经常要 20 秒以上，会把整个搜索拖死，所以不参与聚合。
    # 技术类关键词照样能从网页结果和「技术开发」站点直那里拿到想要的东西。
    if has_sources:
        jobs["cms"] = lambda: cached("c:" + q, 600, lambda: cms_search(q))

    res, errs, times = {}, {}, {}
    # 复用这一个线程池跑全部 job（没有为图片新开池）；多一路 img，所以并发从 6 提到 7，
    # 否则第 7 个任务会排队，图片反而容易被 JOB_TIMEOUT 饿死
    ex = ThreadPoolExecutor(max_workers=7)
    try:
        futs = {k: ex.submit(safe, f) for k, f in jobs.items()}
        for k, fu in futs.items():
            st = time.time()
            try:
                v, e = fu.result(timeout=JOB_TIMEOUT.get(k, 4.0))
            except FuturesTimeout:
                errs[k] = "timeout"
                times[k] = int((time.time() - st) * 1000)
                continue
            times[k] = int((time.time() - st) * 1000)
            if e:
                errs[k] = e
            else:
                res[k] = v
    finally:
        # 不等慢线程跑完，直接放它们自生自灭，保证本页立刻返回
        ex.shutdown(wait=False, cancel_futures=True)

    web, ads = res.get("web", ([], 0))
    film = list(res.get("film", []))
    cms, cms_fails = res.get("cms", ([], []))
    # 采集源给的是 name/pic，B站给的是 title/cover —— 这里统一成卡片字段，
    # 前端只认 title/cover/duration，缺了就会渲染成空白卡片
    videos = [normalize_video_item(x) for x in (list(res.get("video", [])) + list(cms))]

    # 影视栏三路合流：豆瓣精确命中 + 豆瓣片单 + 采集源里的影视条目
    film_tag = res.get("film2", [])
    seen_t = {(f.get("title") or "").strip() for f in film}
    for f in film_tag:
        t = (f.get("title") or "").strip()
        if t and t not in seen_t:
            seen_t.add(t)
            film.append(f)
    # 采集源条目全部是影视资源，直接挂过来并记下它在 video 数组里的下标，
    # 前端点卡片能直接开播（vidx），不用再让用户自己去找
    for idx, v in enumerate(videos):
        if v.get("source") == "B站" or not v.get("title"):
            continue
        film.append({"title": v["title"], "year": "", "type": "影视",
                     "cover": v.get("cover") or "", "vidx": idx,
                     "url": v.get("url") or "", "playable": bool(v.get("playable")),
                     "source": v.get("source") or "采集源"})
        if len(film) > 60:
            break

    # 豆瓣片单里的片子，如果本次采集源结果里已经有同名条目，直接挂上 vidx：
    # 点开就走站内播放，不用再去豆瓣翻（这一步不花任何网络时间）
    _vtitle_idx = {}
    for idx, v in enumerate(videos):
        nt = _norm_title(v.get("title"))
        if nt and v.get("id") and v.get("_src"):
            _vtitle_idx.setdefault(nt, idx)
    for f in film:
        if f.get("vidx") is not None or f.get("id"):
            continue
        fk = _norm_title(f.get("title"))
        if not fk or len(fk) < 2:
            continue
        for vt, idx in _vtitle_idx.items():
            if vt == fk or (fk in vt and len(vt) - len(fk) <= 4):
                f["vidx"] = idx
                f["playable"] = True
                break

    if film and "film" not in ids and len(film) >= 3:
        if not intent or intent[0]["id"] == "general":
            intent.insert(0, {"id": "film", "name": "影视", "score": 5})

    return {
        "query": q,
        "tab": tab,
        "took_ms": int((time.time() - t0) * 1000),
        "intent": intent,
        "web": web,
        "video": videos,
        "film": film,
        "code": res.get("code", []),
        "images": res.get("img", []),
        "sites": site_search(q, intent, web, res.get("sitex", ([], 0))[0]),
        "software": match_software(q),
        "note": relevance_note(q, videos, web),
        "logged": bool(_AUTH.get("cookies")),
        "stats": {"ads_filtered": ads, "sources_ok": sorted(res.keys()),
                  "sources_fail": sorted(errs.keys()) + cms_fails,
                  "errors": errs, "has_sources": has_sources, "times": times},
    }


_COMMENT_CACHE = {}


def github_repos(q, limit=6):
    url = ("https://api.github.com/search/repositories?q=" + urllib.parse.quote(q)
           + f"&sort=stars&order=desc&per_page={limit}")
    body = fetch(url, {"Accept": "application/vnd.github+json"}, timeout=8)
    d = json.loads(body)
    return [{"name": it.get("full_name") or "", "desc": (it.get("description") or "").strip(),
             "stars": fmt_count(it.get("stargazers_count")), "lang": it.get("language") or "",
             "url": it.get("html_url") or ""} for it in d.get("items") or []]


# 这些站正文走 JS 渲染或强反爬，硬抓只会让页面转圈十几秒，直接明说
HARD_BLOCK = {
    "csdn.net": "CSDN 有反爬（返回 521），正文抓不到",
    "juejin.cn": "掘金页面已改为前端渲染，抓不到正文",
    "zhuanlan.zhihu.com": "知乎专栏要求登录才给完整正文",
    "zhihu.com": "知乎要求登录才给完整正文",
    "xiaohongshu.com": "小红书要求登录且强反爬",
    "douyin.com": "抖音页面由脚本渲染，抓不到正文",
    "baidu.com": "百度结果页有反爬",
    "weixin.qq.com": "公众号文章需在微信内打开",
}


def read_article(url):
    host = host_of(url)
    for bad, why in HARD_BLOCK.items():
        if host.endswith(bad):
            return {"ok": False, "title": host, "html": "", "chars": 0, "mode": "blocked",
                    "url": url, "site": host, "reason": why}
    page = fetch(url, {"Referer": "https://cn.bing.com/"}, timeout=12)
    r = article.extract(page, url)
    title = ""
    m = re.search(r"<title[^>]*>([\s\S]*?)</title>", page, re.I)
    if m:
        title = strip_tags(m.group(1)).split("_")[0].split(" - ")[0].strip()
    if not title:
        m = re.search(r'<h1[^>]*>([\s\S]*?)</h1>', page, re.I)
        title = strip_tags(m.group(1)) if m else host_of(url)
    return {"ok": r["chars"] >= 200, "title": title, "html": r["html"],
            "chars": r["chars"], "mode": r["mode"], "url": url, "site": host_of(url),
            "reason": "" if r["chars"] >= 200 else "这个站正文是脚本渲染的，抓不到干净内容，建议原站打开"}


def check_sources():
    """并发体检：每个源打一次最小的搜索请求，判 live / slow / dead。"""
    items = [s for s in load_sources() if s.get("enabled", True)]
    if not items:
        return {"ok": True, "results": []}

    def probe(s):
        api = (s.get("api") or "").strip()
        if not api.startswith("http"):
            return {"name": s.get("name") or "", "api": api, "status": "dead", "ms": 0,
                    "msg": "地址不合法"}
        url = api + ("&" if "?" in api else "?") + "ac=videolist&wd=%E9%80%9F&pg=1"
        t = time.time()
        try:
            body = fetch(url, timeout=6)
            ms = int((time.time() - t) * 1000)
            n = 1 if (("<vod" in body) or ("vod_id" in body)) else 0
            if not n:
                return {"name": s.get("name") or "", "api": api, "ms": ms,
                        "status": "dead", "msg": "返回内容不像采集接口"}
            return {"name": s.get("name") or "", "api": api, "ms": ms,
                    "status": "slow" if ms > 2500 else "live", "msg": "%d ms" % ms}
        except Exception as e:
            return {"name": s.get("name") or "", "api": api,
                    "ms": int((time.time() - t) * 1000), "status": "dead",
                    "msg": type(e).__name__}

    with ThreadPoolExecutor(max_workers=12) as ex:
        results = list(ex.map(probe, items))
    return {"ok": True, "results": results}


# =============================================================== AI 助手
# 规则版：关键词定意图 + 复用聚合搜索。以后接大模型只要给 AI_MODEL_HOOK 赋值，
# 它会先拿到原话，返回 None 就继续走规则版，返回 dict 就直接当结果用。

AI_MODEL_HOOK = None

IMG_SEARCH_URL = "https://cn.bing.com/images/search?q={q}&form=HDRSC2&first={first}"

AI_VIDEO_WORDS = ("视频", "播放", "b站", "B站", "bilibili", "番剧", "电影", "电视剧",
                  "剧集", "综艺", "教程", "mv", "MV", "录像", "直播", "看片", "短片")
AI_ART_WORDS = ("小说", "文章", "阅读", "读书", "章节", "故事", "散文", "诗词", "诗歌",
                "知乎", "公众号", "报道", "资料", "论文", "看文")
AI_IMG_WORDS = ("图片", "壁纸", "照片", "头像", "海报", "封面", "图集", "插画", "配图")
AI_SW_WORDS = ("下载", "安装", "官网", "客户端", "安装包", "exe")
AI_LOCAL_WORDS = ("本地文件", "本地", "我的电脑", "电脑里", "硬盘", "磁盘", "打开文件",
                  "我的桌面", "桌面里", "下载文件夹")

_PATH_RE = re.compile(r'([A-Za-z]:[\\/])')


def extract_path(text):
    """从口语里把带盘符的路径整段抠出来，允许路径里有空格。"""
    t = (text or "").strip()
    for q in ("“", "\"", "'", "「"):
        if q in t:
            closer = {"“": "”", "\"": "\"", "'": "'", "「": "」"}[q]
            seg = t.split(q, 1)[1].split(closer, 1)[0]
            if _PATH_RE.search(seg):
                return seg.strip()
    m = _PATH_RE.search(t)
    if not m:
        return ""
    raw = t[m.start():]
    raw = re.split(r"[，。；;、！？!?]", raw)[0]
    raw = re.split(r"(?:\s|　)(?=打开|帮我|看看|播放|读一下|吧|呢|啊|行吗|可以)", raw)[0]
    raw = raw.strip().strip('"“”\'')
    return raw.strip()

_LOCAL_KIND = {
    "image": (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".avif", ".ico"),
    "video": (".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv", ".m4v", ".ts", ".wmv"),
    "audio": (".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma"),
    "text": (".txt", ".md", ".markdown", ".log", ".json", ".csv", ".srt", ".ass", ".ini", ".yaml", ".yml"),
    "pdf": (".pdf",),
}


def local_kind(path):
    ext = os.path.splitext(path)[1].lower()
    for k, exts in _LOCAL_KIND.items():
        if ext in exts:
            return k
    return "other"


def local_meta(path):
    try:
        p = os.path.abspath((path or "").strip().strip('"“”'))
    except Exception:
        p = ""
    if not p:
        return {"ok": False, "error": "路径为空"}
    if os.path.isdir(p):
        try:
            names = sorted(os.listdir(p))[:80]
        except Exception as e:
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
        items = []
        for n in names:
            fp = os.path.join(p, n)
            if os.path.isdir(fp):
                items.append({"name": n, "path": fp, "kind": "dir", "size": 0})
            else:
                try:
                    size = os.path.getsize(fp)
                except Exception:
                    size = 0
                items.append({"name": n, "path": fp, "kind": local_kind(fp), "size": size})
        return {"ok": True, "kind": "dir", "name": os.path.basename(p) or p,
                "path": p, "items": items, "count": len(items)}
    if not os.path.isfile(p):
        return {"ok": False, "error": "没有这个文件：" + p, "path": p}
    return {"ok": True, "kind": local_kind(p), "name": os.path.basename(p),
            "path": p, "size": os.path.getsize(p),
            "ext": os.path.splitext(p)[1].lower()}


def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%.0f %s" if unit == "B" else "%.1f %s") % (n, unit)
        n /= 1024.0
    return "%.1f GB" % n


def serve_local_file(h, path):
    try:
        p = os.path.abspath((path or "").strip().strip('"“”'))
    except Exception:
        return h._send(400, b"")
    if not os.path.isfile(p):
        return h._send(404, b"")
    size = os.path.getsize(p)
    ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
    if ctype.startswith("text/") or ctype in ("application/json", "application/javascript"):
        ctype += "; charset=utf-8"
    rng = h.headers.get("Range") or ""
    start, end, code = 0, size - 1, 200
    m = re.match(r"bytes=(\d*)-(\d*)", rng)
    if m and size:
        a, b = m.group(1), m.group(2)
        if a:
            start = int(a)
            end = int(b) if b else size - 1
        elif b:  # bytes=-1024 取末尾
            start = max(0, size - int(b))
        if start >= size:
            h.send_response(416)
            h.send_header("Content-Range", "bytes */%d" % size)
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        end = min(end, size - 1)
        code = 206
    length = max(0, end - start + 1)
    h.send_response(code)
    h.send_header("Content-Type", ctype)
    h.send_header("Accept-Ranges", "bytes")
    h.send_header("Content-Length", str(length))
    if code == 206:
        h.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
    h.send_header("Cache-Control", "no-store")
    h.end_headers()
    try:
        with open(p, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(65536, left))
                if not chunk:
                    break
                h.wfile.write(chunk)
                left -= len(chunk)
    except (BrokenPipeError, ConnectionResetError):
        pass
    except Exception:
        pass


def bing_images(q, limit=16, first=1, timeout=5.5):
    txt = fetch(IMG_SEARCH_URL.format(q=urllib.parse.quote(q), first=first),
                {"Referer": "https://cn.bing.com/images/search"}, timeout=timeout)
    txt = htmlmod.unescape(txt or "")
    out, seen = [], set()
    for blk in txt.split('class="iusc"')[1:]:
        mu = re.search(r'"murl":"(.*?)"', blk)
        tu = re.search(r'"turl":"(.*?)"', blk)
        pu = re.search(r'"purl":"(.*?)"', blk)
        tt = re.search(r'"desc":"(.*?)"', blk) or re.search(r'"t":"(.*?)"', blk)
        if not mu:
            continue
        url = mu.group(1)
        if not url.startswith("http") or url in seen:
            continue
        seen.add(url)
        out.append({
            "title": ((tt.group(1) if tt else "") or "图片").strip()[:60],
            "url": url,
            "thumb": (tu.group(1) if tu else url),
            "page": (pu.group(1) if pu else ""),
            "host": host_of(pu.group(1)) if pu else host_of(url),
        })
        if len(out) >= limit:
            break
    return out


_AI_PREFIX = ("帮我", "帮忙", "给我", "我想", "我要", "想要", "请", "麻烦", "能不能", "可以",
              "搜索一下", "搜索", "搜一下", "搜", "查找", "查一下", "查", "找一下", "找找",
              "找", "看一下", "看看", "看", "播放", "打开", "来点", "来一个", "来", "有没有",
              "推荐", "一下", "显示")


def ai_clean_query(text, extra=()):
    t = (text or "").strip().strip("，。！？、,.!?；;“”\"'（）()【】[]")
    changed = True
    while changed:
        changed = False
        for w in _AI_PREFIX:
            if t.startswith(w) and len(t) > len(w):
                t = t[len(w):].strip()
                changed = True
    for suf in list(extra) + ["的视频", "视频", "的图片", "图片", "的小说", "小说",
                              "的文章", "文章", "的", "啊", "吧", "呢", "看一下"]:
        if suf and t.endswith(suf) and len(t) > len(suf):
            t = t[:-len(suf)].strip()
    # 去掉「来几张 / 找几个 / 几个」这类数量词，别让它混进关键词
    t = re.sub(r"^[\u4e00-\u9fa5]{0,2}(?:几|一|两|三|四|五|六|七|八|九|十)"
               r"(?:张|个|篇|条|部|本|款|首|集|段|些|点儿?)(?:的)?", "", t)
    t = re.sub(r"^(?:一些|一点|几张|几个|几篇|几条|几部|几本|几款)", "", t).strip()
    return t or (text or "").strip()


def ai_detect(text):
    t = text or ""
    low = t.lower()
    pm = extract_path(t)
    if pm:
        return "local", pm
    if any(w in t for w in AI_LOCAL_WORDS) and re.search(r"(打开|播放|看看|预览|有什么|里边|里面|文件)", t):
        return "local", ""
    if re.search(r"[A-Za-z]\s*盘", t) and re.search(r"(打开|看看|有什么|文件|里面|里边)", t):
        return "local", ""
    if re.search(r"(打开|看看|看看我的)(我的)?(桌面|下载|文档|图片|音乐|视频)", t):
        return "local", ""
    score = {
        "software": sum(t.count(w) for w in AI_SW_WORDS) * 2,
        "image": sum(t.count(w) for w in AI_IMG_WORDS) * 2,
        "article": sum(t.count(w) for w in AI_ART_WORDS) * 2,
        "video": sum(t.count(w) for w in AI_VIDEO_WORDS) * 2,
    }
    best = max(score, key=lambda k: score[k])
    if score[best] >= 2:
        return best, ai_clean_query(t, {
            "video": ("视频", "电影", "番剧", "剧集"),
            "image": ("图片", "壁纸", "照片", "图集"),
            "article": ("小说", "文章", "故事"),
            "software": ("下载", "安装"),
        }.get(best, ()))
    return "web", ai_clean_query(t)


_AI_TIPS = {
    "video": [{"a": "more", "t": "加载更多"},
              {"a": "kind", "k": "image", "t": "换成图片"},
              {"a": "kind", "k": "article", "t": "找找文章"},
              {"a": "kind", "k": "web", "t": "按网页再搜"}],
    "article": [{"a": "more", "t": "加载更多"},
                {"a": "kind", "k": "video", "t": "换成视频"},
                {"a": "kind", "k": "image", "t": "换成图片"}],
    "image": [{"a": "more", "t": "加载更多"},
              {"a": "kind", "k": "video", "t": "换成视频"},
              {"a": "kind", "k": "article", "t": "找找文章"}],
    "web": [{"a": "kind", "k": "video", "t": "只看视频"},
            {"a": "kind", "k": "article", "t": "只看文章"},
            {"a": "kind", "k": "image", "t": "看几张图"}],
    "software": [{"a": "kind", "k": "web", "t": "看看别人怎么说"}],
    "local": [{"a": "pick", "t": "打开另一个文件"},
              {"a": "kind", "k": "video", "t": "搜同名视频"}],
}


def ai_cards(kind, q, page=1):
    """返回 (卡片列表, 提示语, 是否有更多)"""
    if kind == "video":
        items = cached("ai:v:%s:%d" % (q, page), 600,
                       lambda: bili_search(q, 10, page))
        cards = [{"kind": "video", "bvid": x["bvid"], "title": x["title"], "cover": x["cover"],
                  "author": x["author"], "duration": x["duration"], "play": x["play"],
                  "desc": x["desc"], "url": x["url"]} for x in items if x.get("bvid")]
        reply = ("给你捞了 %d 个「%s」的视频，点卡片就在这儿放，不用跳 B 站。" % (len(cards), q)) \
            if cards else ("「%s」没搜到能站内播放的视频，换个更短的说法试试，比如只留片名。" % q)
        return cards, reply, bool(cards)

    if kind == "image":
        first = (page - 1) * 35 + 1
        items = cached("ai:i:%s:%d" % (q, page), 1800, lambda: bing_images(q, 16, first))
        cards = [{"kind": "image", "title": x["title"], "url": x["url"], "thumb": x["thumb"],
                  "page": x["page"], "host": x["host"]} for x in items]
        reply = ("「%s」的图片在这儿，点开能放大、左右翻。" % q) if cards \
            else ("「%s」没找到合适的图片，换个词试试。" % q)
        return cards, reply, bool(cards)

    if kind == "software":
        sw = match_software(q, 3)
        web, _ = cached("ai:w:%s:1" % q, 600, lambda: bing_web(q + " 官网 下载", 1))
        cards = [{"kind": "software", "title": x.get("name") or "", "url": x.get("url") or "",
                  "note": x.get("note") or "官方下载页"} for x in sw]
        for w in web[:5]:
            cards.append({"kind": "article", "title": w["title"], "url": w["url"],
                          "host": w["host"], "desc": w["desc"]})
        reply = ("找到官方下载入口，直接连官网，不绕第三方站。" if sw
                 else ("没匹配到收录的软件，下面这些网页里应该有官方下载页。"))
        return cards, reply, not sw

    if kind == "article":
        web, _ = cached("ai:w:%s:%d" % (q, page), 600,
                        lambda: bing_web(q, (page - 1) * 10 + 1))
        cards = [{"kind": "article", "title": w["title"], "url": w["url"],
                  "host": w["host"], "desc": w["desc"]} for w in web]
        reply = ("和「%s」有关的 %d 篇，点开就在这儿读正文，读完不跳站。" % (q, len(cards))) \
            if cards else ("「%s」没找到文章，换个书名或标题会准一点。" % q)
        return cards, reply, bool(cards)

    # web
    web, ads = cached("ai:w:%s:%d" % (q, page), 600,
                      lambda: bing_web(q, (page - 1) * 10 + 1))
    cards = [{"kind": "article", "title": w["title"], "url": w["url"],
              "host": w["host"], "desc": w["desc"]} for w in web]
    if not cards:
        vids = cached("ai:vf:%s" % q, 900, lambda: bili_search(q, 6))
        cards = [{"kind": "video", "bvid": x["bvid"], "title": x["title"], "cover": x["cover"],
                  "author": x["author"], "duration": x["duration"], "play": x["play"],
                  "url": x["url"]} for x in vids if x.get("bvid")]
        reply = ("网页那边没结果，倒是在 B 站找到 %d 个「%s」的视频。" % (len(cards), q)) \
            if cards else ("「%s」什么都没找到，换个关键词吧。" % q)
        return cards, reply, False
    reply = ("关于「%s」的 %d 条结果。想读哪篇，点一下我就在这儿给你抓正文。" % (q, len(cards)))
    return cards, reply, True


def ai_local_card(path):
    meta = local_meta(path)
    if not meta.get("ok"):
        return [], ("没找到这个路径：%s。可以检查一下盘符和文件名，或者直接把文件拖进窗口。"
                    % (meta.get("error") or path)), False
    if meta["kind"] == "dir":
        items = [x for x in meta["items"] if x["kind"] != "dir"]
        pref = {"image": 0, "video": 1, "audio": 2, "text": 3, "pdf": 4, "other": 9}
        items.sort(key=lambda x: (pref.get(x["kind"], 8), -x["size"]))
        cards = [{"kind": "local", "path": x["path"], "name": x["name"],
                  "lkind": x["kind"], "size": human_size(x["size"])} for x in items[:24]]
        reply = ("「%s」里有 %d 个能直接打开的文件，点开就在这儿看。" % (meta["name"], len(cards))) \
            if cards else ("「%s」里没有能直接预览的文件。" % meta["name"])
        return cards, reply, False
    cards = [{"kind": "local", "path": meta["path"], "name": meta["name"],
              "lkind": meta["kind"], "size": human_size(meta["size"])}]
    label = {"image": "图片", "video": "视频", "audio": "音频", "text": "文本",
             "pdf": "PDF", "other": "文件"}.get(meta["kind"], "文件")
    return cards, ("找到「%s」（%s，%s），点开就在这儿打开。" % (meta["name"], label, human_size(meta["size"]))), False


def local_alias(text):
    """把「打开桌面 / D盘 / 下载文件夹」这类口语换成真实路径。"""
    home = os.path.expanduser("~")
    alias = {"桌面": "Desktop", "下载": "Downloads", "文档": "Documents",
             "图片": "Pictures", "音乐": "Music", "视频": "Videos"}
    for word, folder in alias.items():
        if word in text:
            p = os.path.join(home, folder)
            if os.path.isdir(p):
                return p
    m = re.search(r"([A-Za-z])\s*盘", text)
    if m:
        p = m.group(1).upper() + ":\\"
        if os.path.isdir(p):
            return p
    return ""


def ai_chat(text, ctx=None):
    t = (text or "").strip()
    force, fq = "", ""
    if isinstance(ctx, dict):
        force = (ctx.get("force") or "").strip()
        fq = (ctx.get("query") or "").strip()
    if force not in ("video", "article", "image", "web", "software"):
        force = ""
    if not t and not (force and fq):
        return {"ok": False, "reply": "说点什么，我来找。", "cards": []}

    if AI_MODEL_HOOK:
        try:
            r = AI_MODEL_HOOK(t, ctx)
            if r:
                return r
        except Exception:
            pass

    if force:
        kind, q = force, (fq or ai_clean_query(t))
    else:
        kind, q = ai_detect(t)
    t0 = time.time()
    if kind == "local":
        if not q:
            q = local_alias(t)
        if q:
            cards, reply, more = ai_local_card(q)
        else:
            cards, reply, more = [], "把文件拖进窗口，或者点输入框左边的「+」挑一个本地文件，图片、视频、音频、txt、PDF 都能在这儿打开。", False
    else:
        cards, reply, more = ai_cards(kind, q, 1)
    return {
        "ok": True, "intent": kind, "query": q, "reply": reply, "cards": cards,
        "chips": _AI_TIPS.get(kind, []), "more": more, "page": 1,
        "took_ms": int((time.time() - t0) * 1000),
    }


def ai_more(kind, q, page=2):
    page = max(2, int(page or 2))
    cards, reply, more = ai_cards(kind if kind in ("video", "article", "image", "web", "software") else "web", q, page)
    return {"ok": True, "intent": kind, "query": q, "reply": reply, "cards": cards,
            "more": more, "page": page}


def ai_readable(q):
    """正文抓不到时，按同一关键词换几篇能读的回来。"""
    q = (q or "").strip()
    if not q:
        return {"ok": False, "error": "缺少关键词"}
    web, _ = cached("ai:w:%s:1" % q, 600, lambda: bing_web(q, 1))
    cands = [w for w in web[:8]
             if not any(host_of(w["url"]).endswith(b) for b in HARD_BLOCK)]
    if not cands:
        return {"ok": False, "error": "这个话题的结果都在要脚本渲染的站，站内读不了"}

    def probe(w):
        try:
            r = read_article(w["url"])
            if r.get("ok"):
                return {"ok": True, "url": r["url"], "title": r["title"], "html": r["html"],
                        "chars": r["chars"], "site": r["site"], "host": host_of(r["url"])}
        except Exception:
            return None
        return None

    with ThreadPoolExecutor(max_workers=3) as ex:
        for r in ex.map(probe, cands[:6]):
            if r:
                return r
    return {"ok": False, "error": "前几篇都抓不到干净正文，换个更具体的标题试试"}


# =============================================================== HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "PureSearch/2.0"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", cache=None, cors=False):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache or "no-store")
        if cors:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def do_GET(self):
        p = urllib.parse.urlparse(self.path)
        path, qs = p.path, urllib.parse.parse_qs(p.query)
        g = lambda k, d="": (qs.get(k, [d])[0] or d)

        try:
            if path == "/api/search":
                q = g("q").strip()
                if not q:
                    return self._json({"error": "缺少关键词"}, 400)
                return self._json(do_search(q, g("tab", "all")))

            if path == "/api/asr/status":
                return self._json({"available": asr_available(),
                                   "model_dir": os.path.isdir(ASR_DIR),
                                   "model": ASR_MODEL,
                                   "loaded": _ASR["model"] is not None,
                                   "err": _ASR["err"]})

            if path == "/api/more":
                q = g("q").strip()
                if not q:
                    return self._json({"error": "缺少关键词"}, 400)
                return self._json(more_results(q, g("type", "video"), g("page", "2")))

            if path == "/api/play":
                bvid = g("bvid")
                page = int(g("page", "1") or 1)
                try:
                    r = bili_play(bvid, 80, page)
                    r["stream"] = "/api/stream?u=%s&r=%s" % (
                        urllib.parse.quote(r["mp4"], safe=""),
                        urllib.parse.quote("https://www.bilibili.com/video/%s/" % bvid, safe=""))
                    r["backup_stream"] = [
                        "/api/stream?u=%s&r=%s" % (urllib.parse.quote(u, safe=""),
                        urllib.parse.quote("https://www.bilibili.com/", safe=""))
                        for u in r["backup"]]
                    return self._json(r)
                except Exception as e:
                    return self._json({"ok": False, "error": str(e)})

            if path == "/api/cms_play":
                src_name, vid = g("source"), g("id")
                eps = cms_detail(src_name, vid)
                return self._json({"ok": bool(eps), "eps": eps})

            if path == "/api/cms_find":
                # 豆瓣片单里的片子点开时，前端拿片名来这里换一条站内可播的记录
                return self._json(cms_find(g("title")))

            if path == "/api/stream":
                return proxy_stream(self, g("u"), g("r"))

            if path == "/api/img":
                try:
                    ctype, data = proxy_image(g("u"))
                    return self._send(200, data, ctype, cache="public, max-age=3600")
                except Exception:
                    return self._send(404, b"")

            if path == "/api/openurl":
                # 让「本机默认浏览器」去打开外链。
                # 为什么需要它：页面一旦跑在内嵌浏览器 / webview / PWA 壳里，window.open 会被静默拦截，
                # 点了没反应；这里由后端（本机进程）调系统默认浏览器，绕开外壳限制。
                return self._json(open_in_browser(g("u")))

            if path == "/api/read":
                return self._json(read_article(g("url")))

            if path == "/api/qr":
                return self._json(qr_generate())

            if path == "/api/qr/poll":
                return self._json(qr_poll(g("key")))

            if path == "/api/auth":
                return self._json(auth_status())

            if path == "/api/sources":
                return self._json({"sources": load_sources(), "fixed": FIXED_COUNT,
                                   "note": "前 %d 个是内置固定源，删不掉也改不了" % FIXED_COUNT})

            if path == "/api/sources/import":
                return self._json(import_sources(g("url")))

            if path == "/api/sources/check":
                return self._json(check_sources())

            if path == "/api/health":
                return self._json({"ok": True, "name": "PureSearch",
                                    "mode": ("exe" if getattr(sys, "frozen", False) else "src"),
                                    "time": time.time()})

            if path == "/api/hot":
                return self._json(load_hot())

            if path == "/api/local/meta":
                return self._json(local_meta(g("path")))

            if path == "/api/ai/readable":
                return self._json(ai_readable(g("q")))

            if path == "/api/local":
                return serve_local_file(self, g("path"))

            if path in ("/ai", "/ai.html"):
                fp = os.path.join(STATIC_DIR, "ai.html")
                if not os.path.exists(fp):
                    return self._json({"error": "ai.html 不存在"}, 404)
                with open(fp, "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")

            if path in ("/", "/index.html"):
                fp = os.path.join(STATIC_DIR, "index.html")
                with open(fp, "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")

            if path.startswith("/static/"):
                fp = os.path.join(STATIC_DIR, os.path.basename(path))
                if os.path.exists(fp):
                    if fp.endswith(".js"):
                        ctype = "application/javascript"
                    elif fp.endswith(".png"):
                        ctype = "image/png"
                    elif fp.endswith(".ico"):
                        ctype = "image/x-icon"
                    elif fp.endswith(".svg"):
                        ctype = "image/svg+xml"
                    elif fp.endswith(".css"):
                        ctype = "text/css"
                    elif fp.endswith(".html"):
                        ctype = "text/html; charset=utf-8"
                    elif fp.endswith(".webmanifest") or fp.endswith(".json"):
                        ctype = "application/json"
                    else:
                        ctype = "application/octet-stream"
                    with open(fp, "rb") as f:
                        return self._send(200, f.read(), ctype, cache="public, max-age=86400")

            if path == "/favicon.ico":
                fp = os.path.join(STATIC_DIR, "icon.ico")
                if os.path.exists(fp):
                    with open(fp, "rb") as f:
                        return self._send(200, f.read(), "image/x-icon", cache="public, max-age=86400")
                return self._send(204, b"")

            return self._json({"error": "not found"}, 404)
        except BrokenPipeError:
            pass
        except Exception as e:
            try:
                self._json({"error": f"{type(e).__name__}: {e}"}, 500)
            except Exception:
                pass

    def do_POST(self):
        p = urllib.parse.urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b"{}"
        try:
            data = json.loads(body or b"{}")
        except Exception:
            data = {}

        if p.path == "/api/asr":
            raw = (data.get("audio") or "").strip()
            if raw.startswith("data:"):
                raw = raw.split(",", 1)[-1]
            try:
                wav = base64.b64decode(raw, validate=False)
            except Exception:
                return self._json({"ok": False, "error": "音频数据解析失败"}, 400)
            try:
                return self._json(asr_text(wav))
            except Exception as e:
                return self._json({"ok": False, "error": "%s: %s" % (type(e).__name__, e)})

        if p.path == "/api/ai/chat":
            try:
                return self._json(ai_chat(data.get("text") or "", data.get("ctx")))
            except Exception as e:
                return self._json({"ok": False, "reply": "刚才没搜动：%s: %s" % (type(e).__name__, e),
                                   "cards": []})

        if p.path == "/api/ai/more":
            try:
                return self._json(ai_more(data.get("intent") or "web", data.get("query") or "",
                                          data.get("page") or 2))
            except Exception as e:
                return self._json({"ok": False, "reply": "翻页出错了：%s: %s" % (type(e).__name__, e),
                                   "cards": []})

        if p.path == "/api/sources":
            srcs = data.get("sources")
            if not isinstance(srcs, list):
                return self._json({"error": "sources 必须是数组"}, 400)
            # 只存用户源；固定 20 源由 save_sources 自动挡掉，改不了也删不掉
            saved = save_sources(srcs[:60])
            return self._json({"ok": True, "sources": load_sources(), "user": saved,
                               "fixed": FIXED_COUNT,
                               "note": "内置 %d 个固定源不受影响" % FIXED_COUNT})

        if p.path == "/api/auth/logout":
            _AUTH.update({"cookies": {}, "uname": "", "uid": 0, "at": 0})
            save_auth()
            for ck in list(COOKIE_JAR):
                if "bilibili" in ck.domain:
                    try:
                        COOKIE_JAR.clear(ck.domain, ck.path, ck.name)
                    except Exception:
                        pass
            return self._json({"ok": True})

        return self._json({"error": "not found"}, 404)


def import_sources(url):
    """支持 LibreTV 那种源列表 JSON（数组或 {sources:[...]}），把 api 字段抽出来。"""
    if not url or not url.startswith("http"):
        raise ValueError("请填订阅链接")
    text = fetch(url, timeout=15)
    d = json.loads(text)
    items = d if isinstance(d, list) else (d.get("sources") or d.get("data") or [])
    conv = []
    for x in items[:30]:
        if not isinstance(x, dict):
            continue
        api = (x.get("api") or x.get("url") or "").strip()
        if not api.startswith("http"):
            continue
        conv.append({"name": (x.get("name") or host_of(api))[:24],
                     "api": api, "enabled": True})
    if not conv:
        raise ValueError("这个链接里没有可用的 api 字段")
    blocked = _fixed_apis()
    conv = [c for c in conv if c["api"].rstrip("/") not in blocked]
    return {"ok": True, "sources": conv, "count": len(conv),
            "note": "内置 %d 个固定源不用重复导入" % FIXED_COUNT}


def cms_detail(src_name, vid):
    for s in load_sources():
        if (s.get("name") or host_of(s["api"])) == src_name:
            base = s["api"]
            sep = "&" if "?" in base else "?"
            text = (fetch(f"{base}{sep}ac=detail&ids={urllib.parse.quote(vid)}", timeout=9) or "").strip()
            # 现在 20 个源全是 JSON 接口：原来的写法遇到 JSON 直接返回 []，
            # 于是前端一律落到「这个源没有可播放的地址（源可能已失效）」
            if text.startswith("{"):
                try:
                    lst = json.loads(text).get("list") or []
                except Exception:
                    lst = []
                if lst:
                    eps = _split_eps(lst[0].get("vod_play_url") or "")
                    if eps:
                        return eps
            if not text.lstrip().startswith("{"):
                try:
                    vids = _xml_videos(text)
                except Exception:
                    vids = []
                if vids and vids[0]["eps"]:
                    return vids[0]["eps"]
    return []


APP_MODE = "exe" if getattr(sys, "frozen", False) else "src"


def find_running(mode=None):
    """本机已有同名实例在跑时返回它的端口，避免双击一次就多一个看不见的服务。"""
    mode = APP_MODE if mode is None else mode
    for p in range(8765, 8795):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/api/health" % p, timeout=0.25) as r:
                d = json.loads(r.read().decode("utf-8", "replace"))
        except Exception:
            continue
        if d.get("name") == "PureSearch" and d.get("mode") == mode:
            return p
    return 0


def find_port(preferred=8766):
    for p in [preferred, 8765, 8767, 8770, 8899]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main():
    def _log(msg):
        # 打包成 exe（无控制台）时也能排查启动问题
        try:
            with open(os.path.join(tempfile.gettempdir(), "puresearch_start.log"), "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
        except Exception:
            pass

    _log("boot: frozen=%s res=%s base=%s" % (getattr(sys, "frozen", False), RES_DIR, BASE_DIR))
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception as e:
        _log("stdout reconfigure failed: %r" % (e,))
    _log("step: load_auth")
    load_auth()
    reuse = 0 if "--no-reuse" in sys.argv else find_running()
    if reuse:
        # 已经在跑了：直接把浏览器指过去然后退出，别再开一个隐身实例
        url = "http://127.0.0.1:%d/" % reuse
        _log("reuse: %s" % url)
        if "--no-open" not in sys.argv:
            webbrowser.open(url)
        return
    _log("step: find_port")
    port = find_port()
    _log("port=%d" % port)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    _log("bound")
    url = f"http://127.0.0.1:{port}/"
    print("=" * 52)
    print("  纯净搜索 · 站内观看版 已启动")
    print(f"  地址：{url}")
    st = auth_status()
    print("  登录：" + (f"{st['uname']}（已授权）" if st["logged"] else "未登录（可在页面右上角扫码）"))
    print("  关闭：Ctrl+C 或直接关掉这个窗口")
    print("=" * 52)
    if "--no-open" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        _log("serving " + url)
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")


if __name__ == "__main__":
    main()

