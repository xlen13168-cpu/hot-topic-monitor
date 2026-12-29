#!/usr/bin/env python3
"""热点选题监控器：
国内（抖音 / B站 / 知乎）+ 全球（X 美区热搜 / Hacker News / GitHub Trending / Product Hunt，配置代理后支持 Reddit / Google Trends）
→ 合并去重 → 本地批量意译（带缓存） → 规则 + 本地大模型打分 → Obsidian 选题看板 + 本地双语网页看板。

仅用 Python 标准库。用法：
    python3 monitor.py                  # 全流程：抓取 + 意译 + 打分 + 输出
    python3 monitor.py --no-llm         # 抓取 + 意译（跳过 AI 选题打分，约 20~40 秒）
    python3 monitor.py --no-llm --no-translate  # 极速抓榜（约 10 秒）
    python3 monitor.py --rebuild-views  # 用最近一次 topics 数据重建日报、Obsidian 与网页看板
    python3 monitor.py --dry-run        # 不写 Obsidian，只写本地 data/
"""
from __future__ import annotations

import argparse
import html as html_lib
import json
import os
import re
import ssl
import sys
import time
import traceback
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import views  # noqa: E402
import enricher  # noqa: E402

TZ = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
PLATFORM_CN = views.PLATFORM_CN
GLOBAL_PLATFORMS = views.GLOBAL_PLATFORMS


def _ssl_context() -> ssl.SSLContext:
    """python.org 版 Python 在 macOS 上可能没装根证书，依次尝试 certifi、系统证书。"""
    try:
        import certifi  # type: ignore
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        pass
    for f in ("/etc/ssl/cert.pem", "/opt/homebrew/etc/openssl@3/cert.pem"):
        if os.path.exists(f):
            return ssl.create_default_context(cafile=f)
    return ssl.create_default_context()


SSL_CTX = _ssl_context()


def load_dotenv(path: Path) -> None:
    """读取 .env 到 os.environ（不覆盖已有环境变量，不打印任何凭据）。"""
    if not path.exists():
        return
    for line in path.read_text("utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ and v:
            os.environ[k] = v


def _active_provider(lc: dict) -> str:
    p = (lc.get("provider") or "auto").lower()
    if p == "gemini":
        return "gemini"
    if p == "ollama":
        return "ollama"
    return "gemini" if os.environ.get("GEMINI_API_KEY") else "ollama"


def call_llm_json(prompt: str, schema: dict, lc: dict, role: str = "score", temperature: float = 0.2) -> tuple[dict, str, int]:
    """统一 JSON 结构化调用：优先 Gemini API（有 GEMINI_API_KEY 时），否则回退本机 Ollama。返回 (json_obj, model_name, total_tokens)。"""
    provider = _active_provider(lc)
    timeout = int(lc.get("timeout_seconds", 180))

    if provider == "gemini":
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not key:
            raise RuntimeError("未配置 GEMINI_API_KEY")
        env_model = os.environ.get("GEMINI_MODEL", "").strip()
        if role == "translate":
            model = env_model or lc.get("gemini_translate_model") or "gemini-3.5-flash-lite"
        else:
            model = env_model or lc.get("gemini_model") or "gemini-3.8-flash"

        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "responseMimeType": "application/json",
                "responseSchema": schema,
            },
        }
        last_err = None
        candidates = [model] + (["gemini-flash-latest"] if model != "gemini-flash-latest" else [])
        for m in candidates:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
            for attempt in range(3):
                try:
                    req = urllib.request.Request(
                        url,
                        data=json.dumps(body).encode("utf-8"),
                        headers={"Content-Type": "application/json", "x-goog-api-key": key},
                    )
                    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
                        resp = json.loads(r.read().decode("utf-8"))
                    txt = resp["candidates"][0]["content"]["parts"][0]["text"]
                    tokens = int((resp.get("usageMetadata") or {}).get("totalTokenCount") or 0)
                    return json.loads(txt), m, tokens
                except urllib.error.HTTPError as e:
                    err_body = e.read().decode("utf-8", "replace").replace(key, "***")
                    last_err = RuntimeError(f"Gemini HTTP {e.code}: {err_body[:240]}")
                    if e.code == 404:
                        break  # 换下一个候选模型
                    time.sleep(2.0 * (attempt + 1))
                except Exception as e:  # noqa: BLE001
                    last_err = RuntimeError(str(e).replace(key, "***"))
                    time.sleep(1.5 * (attempt + 1))
        raise last_err or RuntimeError("Gemini 调用失败")

    # Ollama 回退
    model = lc.get("translate_model") if role == "translate" else lc.get("model")
    model = model or "gemma4:31b"
    url = lc["base_url"].rstrip("/") + "/api/chat"
    body = {
        "model": model, "stream": False, "think": False, "format": schema,
        "options": {"temperature": temperature, "num_ctx": 8192},
        "messages": [{"role": "user", "content": prompt}],
    }
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=int(lc.get("timeout_seconds", 600))) as r:
        resp = json.loads(r.read().decode("utf-8"))
    tokens = int(resp.get("prompt_eval_count") or 0) + int(resp.get("eval_count") or 0)
    return json.loads(resp["message"]["content"]), model, tokens


# ---------------------------------------------------------------- 网络
def _opener(proxy: str = "") -> urllib.request.OpenerDirector:
    handlers: list = [urllib.request.HTTPSHandler(context=SSL_CTX)]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


def get_text(url: str, timeout: int = 15, headers: dict | None = None, proxy: str = "") -> str:
    h = {"User-Agent": UA, "Accept": "text/html,application/json,application/xml,*/*"}
    h.update(headers or {})
    op = _opener(proxy)
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=h)
            with op.open(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.2 * (attempt + 1))
    raise RuntimeError(f"请求失败 {url}: {last}")


def get_json(url: str, timeout: int = 15, headers: dict | None = None, proxy: str = ""):
    h = {"Accept": "application/json, text/plain, */*"}
    h.update(headers or {})
    return json.loads(get_text(url, timeout=timeout, headers=h, proxy=proxy))


def newsnow(source_id: str):
    """newsnow 公共聚合接口。"""
    d = get_json(f"https://newsnow.busiyi.world/api/s?id={source_id}")
    return d.get("items") or []


def _parse_num_str(s: str) -> int:
    m = re.search(r"([\d.,]+)\s*([KkMm万])?", s or "")
    if not m:
        return 0
    val = float(m.group(1).replace(",", ""))
    unit = (m.group(2) or "").upper()
    if unit == "M":
        return int(val * 1_000_000)
    if unit == "K":
        return int(val * 1_000)
    if unit == "万":
        return int(val * 10_000)
    return int(val)


# ---------------------------------------------------------------- 国内抓取
def fetch_douyin(limit: int) -> list[dict]:
    items = []
    try:
        d = get_json("https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/")
        for i, w in enumerate((d.get("word_list") or [])[:limit], 1):
            word = w.get("word", "").strip()
            if not word:
                continue
            items.append({
                "platform": "douyin", "kind": "热搜词", "rank": i, "title": word,
                "url": "https://www.douyin.com/search/" + urllib.parse.quote(word),
                "heat": int(w.get("hot_value") or 0), "heat_text": f"{int(w.get('hot_value') or 0)/1e4:.0f} 万热度",
                "excerpt": "", "meta": {"label": w.get("label")},
            })
    except Exception as e:  # noqa: BLE001
        print(f"[抖音] 主接口失败，改用备用源：{e}", file=sys.stderr)
    if not items:
        for i, w in enumerate(newsnow("douyin")[:limit], 1):
            items.append({"platform": "douyin", "kind": "热搜词", "rank": i, "title": w["title"],
                          "url": w.get("url", ""), "heat": 0, "heat_text": "", "excerpt": "", "meta": {"source": "newsnow"}})
    return items


def fetch_bilibili(limit_pop: int, limit_hot: int) -> list[dict]:
    items = []
    try:
        d = get_json(f"https://api.bilibili.com/x/web-interface/popular?ps={limit_pop}&pn=1")
        for i, v in enumerate(d["data"]["list"][:limit_pop], 1):
            st = v.get("stat") or {}
            items.append({
                "platform": "bilibili", "kind": "热门视频", "rank": i, "title": v.get("title", ""),
                "url": f"https://www.bilibili.com/video/{v.get('bvid')}",
                "heat": int(st.get("view") or 0),
                "heat_text": f"播放 {int(st.get('view') or 0)/1e4:.1f}万 · 赞 {int(st.get('like') or 0)/1e4:.1f}万 · 评 {st.get('reply', 0)}",
                "excerpt": (v.get("desc") or "")[:160],
                "meta": {"tname": v.get("tname"), "up": (v.get("owner") or {}).get("name"),
                         "duration_s": v.get("duration"), "pubdate": v.get("pubdate"),
                         "like": st.get("like"), "coin": st.get("coin"), "favorite": st.get("favorite"),
                         "share": st.get("share"), "reply": st.get("reply"), "danmaku": st.get("danmaku"),
                         "rcmd_reason": ((v.get("rcmd_reason") or {}).get("content") or "")},
            })
    except Exception as e:  # noqa: BLE001
        print(f"[B站热门] 失败：{e}", file=sys.stderr)
    try:
        d = get_json(f"https://s.search.bilibili.com/main/hotword?limit={limit_hot}")
        for i, w in enumerate((d.get("list") or [])[:limit_hot], 1):
            kw = (w.get("show_name") or w.get("keyword") or "").strip()
            if not kw:
                continue
            items.append({
                "platform": "bilibili", "kind": "热搜词", "rank": i, "title": kw,
                "url": "https://search.bilibili.com/all?keyword=" + urllib.parse.quote(kw),
                "heat": int(w.get("heat_score") or 0), "heat_text": f"热度 {int(w.get('heat_score') or 0)/1e4:.0f}万",
                "excerpt": "", "meta": {},
            })
    except Exception as e:  # noqa: BLE001
        print(f"[B站热搜] 失败：{e}", file=sys.stderr)
    return items


def fetch_zhihu(limit: int) -> list[dict]:
    items = []
    try:
        d = get_json(f"https://api.zhihu.com/topstory/hot-list?limit={limit}")
        for i, it in enumerate((d.get("data") or [])[:limit], 1):
            t = it.get("target") or {}
            qid = t.get("id")
            heat_txt = it.get("detail_text") or ""
            m = re.search(r"([\d.]+)\s*万", heat_txt)
            items.append({
                "platform": "zhihu", "kind": "热榜问题", "rank": i, "title": t.get("title", ""),
                "url": f"https://www.zhihu.com/question/{qid}",
                "heat": int(float(m.group(1)) * 1e4) if m else 0, "heat_text": heat_txt,
                "excerpt": (t.get("excerpt") or "")[:200],
                "meta": {"answer_count": t.get("answer_count"), "follower_count": t.get("follower_count")},
            })
    except Exception as e:  # noqa: BLE001
        print(f"[知乎] 主接口失败，改用备用源：{e}", file=sys.stderr)
    if not items:
        for i, w in enumerate(newsnow("zhihu")[:limit], 1):
            items.append({"platform": "zhihu", "kind": "热榜问题", "rank": i, "title": w["title"],
                          "url": w.get("url", ""), "heat": 0, "heat_text": (w.get("extra") or {}).get("info", ""),
                          "excerpt": (w.get("extra") or {}).get("hover", "")[:200], "meta": {"source": "newsnow"}})
    return items


# ---------------------------------------------------------------- 全球抓取
def fetch_x(limit: int, proxy: str = "") -> list[dict]:
    """X 美区实时热搜（via getdaytrends.com，免登录直连可用）。"""
    page = get_text("https://getdaytrends.com/united-states/", timeout=15, proxy=proxy)
    # 只取页面第一张「Now」榜单，避免把历史榜单混进来
    first_table = re.search(r"<table[^>]*class=\"[^\"]*trends[^\"]*\"[^>]*>.*?</table>", page, flags=re.S)
    scope = first_table.group(0) if first_table else page
    items, seen = [], set()
    for row in re.findall(r"<tr[^>]*>.*?</tr>", scope, flags=re.S):
        a = re.search(r'<a[^>]*class="string"[^>]*href="(/united-states/trend/[^"]+)"[^>]*>([^<]+)</a>', row)
        if not a:
            a = re.search(r'<a[^>]*href="(/united-states/trend/[^"]+)"[^>]*>([^<]+)</a>', row)
        if not a:
            continue
        word = html_lib.unescape(a.group(2)).strip()
        if not word or word.lower() in seen:
            continue
        seen.add(word.lower())
        dm = re.search(r'<div class="desc">(.*?)</div>', row, flags=re.S)
        vol_txt = html_lib.unescape(re.sub(r"<[^>]+>", "", dm.group(1)).strip()) if dm else ""
        items.append({
            "platform": "x", "kind": "美区热搜", "rank": len(items) + 1, "title": word,
            "url": "https://x.com/search?q=" + urllib.parse.quote(word),
            "heat": _parse_num_str(vol_txt),
            "heat_text": vol_txt or f"X 美区 #{len(items) + 1}",
            "excerpt": "", "meta": {"region": "US", "trend_page": "https://getdaytrends.com" + a.group(1)},
        })
        if len(items) >= limit:
            break
    return items


def fetch_hackernews(limit: int, proxy: str = "") -> list[dict]:
    items = []
    try:
        d = get_json(f"https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage={limit}", timeout=15, proxy=proxy)
        for i, h in enumerate((d.get("hits") or [])[:limit], 1):
            oid = h.get("objectID", "")
            hn_url = f"https://news.ycombinator.com/item?id={oid}"
            ext_url = h.get("url") or hn_url
            pts = int(h.get("points") or 0)
            cmts = int(h.get("num_comments") or 0)
            items.append({
                "platform": "hackernews", "kind": "首页热榜", "rank": i, "title": (h.get("title") or "").strip(),
                "url": ext_url,
                "heat": pts,
                "heat_text": f"{pts} 赞 · {cmts} 评论",
                "excerpt": f"HN 讨论：{hn_url}" if ext_url != hn_url else "",
                "meta": {"hn_id": oid, "hn_url": hn_url, "comments": cmts, "author": h.get("author")},
            })
    except Exception as e:  # noqa: BLE001
        print(f"[HN] 主接口失败，改用备用源：{e}", file=sys.stderr)
    if not items:
        for i, w in enumerate(newsnow("hackernews")[:limit], 1):
            info = (w.get("extra") or {}).get("info", "")
            items.append({"platform": "hackernews", "kind": "首页热榜", "rank": i, "title": w["title"],
                          "url": w.get("url", ""), "heat": _parse_num_str(info), "heat_text": info,
                          "excerpt": "", "meta": {"source": "newsnow"}})
    return items


def fetch_github(limit: int) -> list[dict]:
    items = []
    for i, w in enumerate(newsnow("github-trending-today")[:limit], 1):
        raw_title = re.sub(r"\s*/\s*", "/", (w.get("title") or "").strip())
        raw_title = re.sub(r"\s+", " ", raw_title)
        extra = w.get("extra") or {}
        info = (extra.get("info") or "").strip()
        desc = (extra.get("hover") or "").strip()
        items.append({
            "platform": "github", "kind": "今日飙升", "rank": i, "title": raw_title,
            "url": w.get("url", ""),
            "heat": _parse_num_str(info),
            "heat_text": info.replace("✰", "★") if info else f"GitHub #{i}",
            "excerpt": desc[:200], "meta": {"source": "newsnow"},
        })
    return items


def fetch_producthunt(limit: int, proxy: str = "") -> list[dict]:
    items = []
    try:
        for i, w in enumerate(newsnow("producthunt")[:limit], 1):
            extra = w.get("extra") or {}
            info = (extra.get("info") or "").strip()
            desc = (extra.get("hover") or "").strip()
            url = (w.get("url") or "").split("?utm_")[0]
            items.append({
                "platform": "producthunt", "kind": "今日新品", "rank": i, "title": (w.get("title") or "").strip(),
                "url": url,
                "heat": _parse_num_str(info),
                "heat_text": f"{_parse_num_str(info)} 票" if _parse_num_str(info) else info,
                "excerpt": desc[:200], "meta": {"source": "newsnow"},
            })
    except Exception as e:  # noqa: BLE001
        print(f"[Product Hunt] newsnow 失败，改用官方 RSS：{e}", file=sys.stderr)
    if not items:
        xml_txt = get_text("https://www.producthunt.com/feed", timeout=15, proxy=proxy)
        root = ET.fromstring(xml_txt)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        for i, ent in enumerate(root.findall("a:entry", ns)[:limit], 1):
            t = (ent.findtext("a:title", "", ns) or "").strip()
            link_el = ent.find("a:link", ns)
            u = link_el.attrib.get("href", "") if link_el is not None else ""
            items.append({"platform": "producthunt", "kind": "今日新品", "rank": i, "title": t,
                          "url": u, "heat": 0, "heat_text": f"PH #{i}", "excerpt": "", "meta": {"source": "rss"}})
    return items


def fetch_reddit(limit: int, proxy: str) -> list[dict]:
    """仅在配置了代理时启用（抓取 AI/科技高信号版块）。"""
    subs = "LocalLLaMA+artificial+MachineLearning+singularity+technology"
    d = get_json(f"https://www.reddit.com/r/{subs}/hot.json?limit={limit}", timeout=15,
                 headers={"User-Agent": "HotTopicMonitor/0.2 (personal research)"}, proxy=proxy)
    items = []
    for i, ch in enumerate((d.get("data") or {}).get("children") or [], 1):
        p = ch.get("data") or {}
        if p.get("stickied"):
            continue
        ups = int(p.get("ups") or 0)
        cmts = int(p.get("num_comments") or 0)
        sub = p.get("subreddit", "")
        items.append({
            "platform": "reddit", "kind": f"r/{sub}", "rank": len(items) + 1, "title": (p.get("title") or "").strip(),
            "url": "https://www.reddit.com" + (p.get("permalink") or ""),
            "heat": ups, "heat_text": f"{ups} 赞 · {cmts} 评论",
            "excerpt": (p.get("selftext") or "")[:180], "meta": {"subreddit": sub, "ext_url": p.get("url")},
        })
        if len(items) >= limit:
            break
    return items


def fetch_googletrends(limit: int, proxy: str) -> list[dict]:
    """仅在配置了代理时启用（Google Trends 美区每日飙升）。"""
    xml_txt = get_text("https://trends.google.com/trending/rss?geo=US", timeout=15, proxy=proxy)
    root = ET.fromstring(xml_txt)
    ns = {"ht": "https://trends.google.com/trending/rss"}
    items = []
    for i, it in enumerate(root.findall(".//item")[:limit], 1):
        t = (it.findtext("title") or "").strip()
        traffic = (it.findtext("ht:approx_traffic", "", ns) or "").strip()
        news_title = (it.findtext("ht:news_item/ht:news_item_title", "", ns) or "").strip()
        news_url = (it.findtext("ht:news_item/ht:news_item_url", "", ns) or "").strip()
        items.append({
            "platform": "googletrends", "kind": "美区飙升", "rank": i, "title": t,
            "url": news_url or ("https://trends.google.com/trends/explore?q=" + urllib.parse.quote(t)),
            "heat": _parse_num_str(traffic), "heat_text": f"{traffic} 搜索" if traffic else f"Google #{i}",
            "excerpt": news_title[:160], "meta": {"region": "US"},
        })
    return items


# ---------------------------------------------------------------- 合并
EN_STOP = {
    "the", "and", "for", "with", "from", "into", "that", "this", "are", "was", "were", "has", "have",
    "your", "you", "how", "why", "what", "who", "when", "where", "new", "after", "about", "can", "will",
    "not", "but", "all", "out", "our", "its", "one", "two", "using", "via", "show", "ask", "tell",
}


def _has_cn(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


def _cn_grams(text: str) -> set[str]:
    s = re.sub(r"[^\w\u4e00-\u9fff]", "", (text or "").lower()).replace("_", "")
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _en_words(text: str) -> set[str]:
    ws = re.findall(r"[a-z0-9][a-z0-9\-+#]{1,}", (text or "").lower())
    return {w for w in ws if len(w) >= 3 and w not in EN_STOP}


def title_similar(a: str, b: str) -> float:
    na = re.sub(r"[^\w\u4e00-\u9fff]", "", (a or "").lower())
    nb = re.sub(r"[^\w\u4e00-\u9fff]", "", (b or "").lower())
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    # 英文/拉丁标题按词重合度计算，避免 "Lana"/"havana" 因 2-gram 误合并长句
    if not _has_cn(a) and not _has_cn(b):
        wa, wb = _en_words(a), _en_words(b)
        if not wa or not wb:
            return 0.0
        inter = len(wa & wb)
        if inter < 2:
            return 0.0
        return inter / min(len(wa), len(wb))
    # 中文标题按字符 2-gram，且至少 3 个重叠双字
    ga, gb = _cn_grams(a), _cn_grams(b)
    if len(ga) < 3 or len(gb) < 3:
        return 0.0
    inter = len(ga & gb)
    if inter < 3:
        return 0.0
    return inter / min(len(ga), len(gb))


def cluster(items: list[dict], thr: float = 0.55) -> list[dict]:
    topics: list[dict] = []
    for it in items:
        best, best_s = None, 0.0
        for tp in topics:
            # 仅与簇首标题比对，防止单链传递把不相关话题串成一大坨
            s = title_similar(it["title"], tp["items"][0]["title"])
            if s > best_s:
                best, best_s = tp, s
        if best is not None and best_s >= thr:
            best["items"].append(it)
        else:
            topics.append({"items": [it]})
    pref = {"热榜问题": 0, "首页热榜": 0, "今日飙升": 1, "今日新品": 1, "热门视频": 2, "热搜词": 2, "美区热搜": 2}
    for i, tp in enumerate(topics):
        its = tp["items"]
        rep = sorted(its, key=lambda x: (pref.get(x["kind"], 5), x["rank"]))[0]
        plats = sorted({x["platform"] for x in its})
        has_g = any(p in GLOBAL_PLATFORMS for p in plats)
        has_c = any(p not in GLOBAL_PLATFORMS for p in plats)
        tp["id"] = i + 1
        tp["title"] = rep["title"]
        tp["title_orig"] = rep["title"]
        tp["platforms"] = plats
        tp["region"] = "both" if (has_g and has_c) else ("global" if has_g else "cn")
    return topics


# ---------------------------------------------------------------- 批量意译 + 缓存
TRANS_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "integer"},
            "zh": {"type": "string"},
            "ctx": {"type": "string"},
        },
        "required": ["id", "zh", "ctx"],
    }}},
    "required": ["items"],
}

TRANS_PROMPT = """你是一名科技与自媒体编译编辑。请把下面海外热榜条目的标题意译成自然、好懂的简体中文（zh），并给一句≤28字的中文背景说明（ctx，如果本身清晰或不确定就留空字符串""，不要编造）。
要求：
1. zh 必须翻成自然流畅的简体中文，不要把英文整句原样照抄进 zh；知名专有名词（如 Claude、Anthropic、OpenAI、GitHub、Cursor、Lean 等）可保留英文。
2. 如果是 GitHub 开源项目或 Product Hunt 新品且附带了英文简介，请写成「项目名：中文一句话功能」，让读者一眼看懂它干什么用。
3. 如果是 X 热搜标签（#Tag）或人名地名，自然意译即可。

按 JSON 输出 items 数组，每项含 id、zh、ctx。

待翻译列表：
{entries}
"""


def _needs_translate(tp: dict) -> bool:
    t = tp.get("title_orig") or tp.get("title") or ""
    cn_chars = len(re.findall(r"[\u4e00-\u9fff]", t))
    if tp.get("region") == "global":
        # GitHub / PH 带英文简介的即使标题里偶有中文，也值得统一意译成「项目名：功能」
        if any(it["platform"] in ("github", "producthunt") for it in tp["items"]):
            return cn_chars < 6
        return cn_chars < 3
    return False


def _trans_cache_key(tp: dict) -> str:
    base = (tp.get("title_orig") or tp.get("title") or "").strip().lower()
    ex = (tp["items"][0].get("excerpt") or "").strip()[:80].lower()
    plat = tp["items"][0]["platform"]
    if plat in ("github", "producthunt") and ex:
        return f"{plat}|{base}|{ex}"
    return f"{plat}|{base}"


def translate_topics(topics: list[dict], lc: dict, cache_path: Path) -> str:
    cache: dict = {}
    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            cache = {}

    todo = []
    hit_count = 0
    for tp in topics:
        if not _needs_translate(tp):
            continue
        ck = _trans_cache_key(tp)
        if ck in cache and cache[ck].get("zh"):
            tp["title_zh"] = cache[ck]["zh"]
            tp["context_zh"] = cache[ck].get("ctx", "")
            tp["title"] = tp["title_zh"]
            hit_count += 1
        else:
            todo.append((tp, ck))

    if not todo:
        return f"海外意译：命中缓存 {hit_count} 条，无需新翻"

    provider = _active_provider(lc)
    bs = int(lc.get("gemini_translate_batch_size", 35) if provider == "gemini" else lc.get("translate_batch_size", 20))
    done, total_tok, used_model = 0, 0, ""
    for s in range(0, len(todo), bs):
        batch = todo[s:s + bs]
        lines = []
        for idx, (tp, _) in enumerate(batch, 1):
            it = tp["items"][0]
            p_cn = PLATFORM_CN.get(it["platform"], it["platform"])
            ex = (it.get("excerpt") or "").strip()
            if ex and not ex.startswith("HN 讨论："):
                lines.append(f"{idx}. [{p_cn}] {tp['title_orig']} — 简介: {ex[:140]}")
            else:
                lines.append(f"{idx}. [{p_cn}] {tp['title_orig']}")
        try:
            obj, used_model, tok = call_llm_json(TRANS_PROMPT.format(entries="\n".join(lines)), TRANS_SCHEMA, lc, role="translate", temperature=0.1)
            total_tok += tok
            got = {int(x["id"]): x for x in obj.get("items", []) if "id" in x}
        except Exception as e:  # noqa: BLE001
            print(f"[翻译] 第 {s // bs + 1} 批失败：{e}", file=sys.stderr)
            continue
        for idx, (tp, ck) in enumerate(batch, 1):
            if idx in got and (got[idx].get("zh") or "").strip():
                zh = got[idx]["zh"].strip()
                ctx = (got[idx].get("ctx") or "").strip()
                tp["title_zh"] = zh
                tp["context_zh"] = ctx
                tp["title"] = zh
                cache[ck] = {"zh": zh, "ctx": ctx}
                done += 1
        print(f"[翻译] 已意译 {min(s + bs, len(todo))}/{len(todo)}", file=sys.stderr)

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1), "utf-8")
    tok_s = f"，{total_tok} tok" if total_tok else ""
    return f"海外意译({used_model or provider})：新翻 {done}/{len(todo)} 条，复用缓存 {hit_count} 条{tok_s}"


# ---------------------------------------------------------------- 规则分
def _kw_in(word: str, low: str) -> bool:
    w = word.lower()
    if re.fullmatch(r"[a-z0-9 .\-]+", w):  # 英文词按词边界匹配，避免 ai 命中 mail
        return re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", low) is not None
    return w in low


def track_hits(text: str, kw: dict) -> tuple[int, list[str]]:
    hits, score = [], 0
    low = text.lower()
    for w in kw.get("强相关", []):
        if _kw_in(w, low):
            hits.append(w)
            score += 8
    for w in kw.get("中相关", []):
        if _kw_in(w, low):
            hits.append(w)
            score += 3
    return min(score, 15), hits


def rule_score(tp: dict, kw: dict, sizes: dict) -> None:
    heat = 0.0
    for it in tp["items"]:
        n = sizes.get((it["platform"], it["kind"]), 30) or 30
        heat = max(heat, 25 * (1 - (it["rank"] - 1) / n))
    n_plats = len(tp["platforms"])
    cross = 0 if n_plats <= 1 else (10 if n_plats == 2 else 15)
    parts = [tp.get("title", ""), tp.get("title_orig", ""), tp.get("context_zh", "")]
    for x in tp["items"]:
        parts += [x.get("title", ""), x.get("excerpt", ""), str((x.get("meta") or {}).get("tname") or "")]
    track, hits = track_hits(" ".join(parts), kw)
    tp["rule"] = {"heat": round(heat, 1), "cross": cross, "track": track, "track_hits": hits}
    tp["pre_score"] = round(heat + cross + track, 1)


# ---------------------------------------------------------------- 大模型分
LLM_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "integer"},
            "summary": {"type": "string"},
            "visual": {"type": "integer"}, "insight": {"type": "integer"},
            "audience": {"type": "integer"}, "fit": {"type": "integer"}, "timeliness": {"type": "integer"},
            "risk": {"type": "string", "enum": ["低", "中", "高"]}, "risk_reason": {"type": "string"},
            "format": {"type": "string"}, "angle": {"type": "string"}, "title_idea": {"type": "string"},
            "reason": {"type": "string"},
        },
        "required": ["id", "summary", "visual", "insight", "audience", "fit", "timeliness",
                     "risk", "risk_reason", "format", "angle", "title_idea", "reason"],
    }}},
    "required": ["items"],
}

LLM_PROMPT = """你是一名资深中文自媒体选题编辑。账号定位：{profile}

下面是今天国内（抖音/B站/知乎）与海外（X/HN/GitHub/Product Hunt 等）热榜上的若干话题。请逐条判断“这个中文账号是否值得据此做一条视频”，按下列维度打分（整数）：
- visual 画面与素材可得性 0-10：是否有现成画面、数据图、演示、项目界面可用，能否不侵权地做出来
- insight 解读空间/信息差 0-10：是否有可讲清楚的背景、数据、逻辑；海外已火但国内还没普及的科技/AI 话题信息差较高
- audience 受众兴趣与传播性 0-10：中文短视频观众是否愿意点开、讨论、转发
- fit 与账号定位契合 0-10：与上面账号定位越贴合越高；纯娱乐、游戏宣发、明星八卦、纯政治口水一般 ≤3
- timeliness 时效窗口 0-5：5=今天必须做，3=本周内有效，1=长期可做或已过气
- risk 风险：低/中/高。时政军事外交、突发灾难伤亡、未证实传闻、涉未成年人或个人隐私、医疗健康断言 → 至少“中”；容易引发站队或违规的 → “高”
- summary 用一句中文说明这个热点到底是什么（不确定就写“信息不足”，不要编造身份或事实）
- format 推荐形式：如“60秒竖屏快讯”“3-5分钟解读”“图文轮播”“不建议做”
- angle 推荐切入角度（一句中文，具体）
- title_idea 一个中文候选标题（≤25字，不要标题党）
- reason 一句中文说明打分理由

只依据给出的材料判断，不要虚构事实。按 JSON 输出，items 中每条包含 id。

话题列表：
{topics}
"""


def topic_brief(tp: dict) -> str:
    reg = {"cn": "国内", "global": "全球", "both": "国内外"}[tp.get("region", "cn")]
    head = f"[id={tp['id']}｜{reg}] {tp['title']}"
    if tp.get("title_orig") and tp["title_orig"] != tp["title"]:
        head += f"（原文：{tp['title_orig']}）"
    lines = [head]
    if tp.get("context_zh"):
        lines.append(f"  背景：{tp['context_zh']}")
    for it in tp["items"][:4]:
        meta = it.get("meta") or {}
        extra = []
        if meta.get("tname"):
            extra.append(f"分区:{meta['tname']}")
        if meta.get("up"):
            extra.append(f"UP:{meta['up']}")
        lines.append(f"  - {PLATFORM_CN.get(it['platform'], it['platform'])}{it['kind']} 第{it['rank']}名 {it['heat_text']} {' '.join(extra)}")
        if it.get("excerpt"):
            lines.append(f"    摘要：{it['excerpt'][:140]}")
    return "\n".join(lines)


def pick_candidates(topics: list[dict], max_cands: int) -> list[dict]:
    """分层抽样：国内和全球各占一半名额，避免一边把另一边挤掉。"""
    cn = sorted([t for t in topics if t.get("region") != "global"], key=lambda t: t["pre_score"], reverse=True)
    gl = sorted([t for t in topics if t.get("region") == "global"], key=lambda t: t["pre_score"], reverse=True)
    if not gl:
        return cn[:max_cands]
    half = max_cands // 2
    sel_cn = cn[:half]
    sel_gl = gl[:max_cands - len(sel_cn)]
    # 如某一边不足，用另一边补足
    rem = max_cands - len(sel_cn) - len(sel_gl)
    if rem > 0:
        if len(cn) > len(sel_cn):
            sel_cn += cn[len(sel_cn):len(sel_cn) + rem]
        elif len(gl) > len(sel_gl):
            sel_gl += gl[len(sel_gl):len(sel_gl) + rem]
    return sel_cn + sel_gl


def llm_score(topics: list[dict], cfg: dict, profile: str) -> str:
    provider = _active_provider(cfg)
    bs = int(cfg.get("gemini_batch_size", 16) if provider == "gemini" else cfg.get("batch_size", 8))
    done, total_tok, used_model = 0, 0, ""
    for s in range(0, len(topics), bs):
        batch = topics[s:s + bs]
        prompt = LLM_PROMPT.format(profile=profile, topics="\n\n".join(topic_brief(t) for t in batch))
        try:
            obj, used_model, tok = call_llm_json(prompt, LLM_SCHEMA, cfg, role="score", temperature=0.2)
            total_tok += tok
            got = {int(x["id"]): x for x in obj.get("items", []) if "id" in x}
        except Exception as e:  # noqa: BLE001
            print(f"[LLM] 第 {s // bs + 1} 批失败：{e}", file=sys.stderr)
            continue
        for tp in batch:
            if tp["id"] in got:
                tp["llm"] = got[tp["id"]]
                done += 1
        print(f"[LLM] 已评估 {min(s + bs, len(topics))}/{len(topics)}", file=sys.stderr)
    label = "云端" if provider == "gemini" else "本地"
    tok_s = f"，{total_tok} tok" if total_tok else ""
    return f"{label}模型 {used_model or provider} 评估 {done}/{len(topics)} 个候选{tok_s}"


def clamp(v, lo, hi):
    try:
        return max(lo, min(hi, int(v)))
    except Exception:  # noqa: BLE001
        return lo


def final_score(tp: dict) -> None:
    r = tp["rule"]
    base = r["heat"] + r["cross"] + r["track"]  # 0-55
    L = tp.get("llm")
    if L:
        video = (clamp(L["visual"], 0, 10) + clamp(L["insight"], 0, 10) + clamp(L["audience"], 0, 10)
                 + clamp(L["fit"], 0, 10) + clamp(L["timeliness"], 0, 5))  # 0-45
        penalty = {"低": 0, "中": 10, "高": 25}.get(L.get("risk"), 10)
        tp["score"] = round(max(0, base + video - penalty), 1)
        tp["score_parts"] = {"热度": r["heat"], "跨平台": r["cross"], "赛道": r["track"], "视频适配": video, "风险扣分": -penalty}
    else:
        tp["score"] = round(base, 1)
        tp["score_parts"] = {"热度": r["heat"], "跨平台": r["cross"], "赛道": r["track"], "视频适配": "未评估"}


# ---------------------------------------------------------------- 输出
def md_escape(s: str) -> str:
    return (s or "").replace("|", "／").replace("\n", " ").strip()


def write_brief(topics: list[dict], now: datetime, path: Path) -> None:
    """生成精简待审文本（约 4000~5000 tokens），方便随时让云端 AI 快速终审。"""
    ranked = sorted(topics, key=lambda t: t.get("score", 0), reverse=True)
    cn = [t for t in ranked if t.get("region") != "global"]
    gl = [t for t in ranked if t.get("region") == "global"]
    lines = [f"# 热点待审简报 {now.strftime('%Y-%m-%d %H:%M')}（国内 {len(cn)} / 全球 {len(gl)}）", ""]
    for label, arr in [("国内前 20", cn[:20]), ("全球前 20", gl[:20])]:
        lines.append(f"## {label}")
        for i, t in enumerate(arr, 1):
            plats = ",".join(PLATFORM_CN.get(p, p) for p in t["platforms"])
            it = views.primary_item(t)
            orig = f" ({t['title_orig']})" if t.get("title_orig") and t["title_orig"] != t["title"] else ""
            ex = (t.get("context_zh") or it.get("excerpt") or "")[:90].replace("\n", " ")
            lines.append(f"{i}. [{t['score']}|{plats}] {t['title']}{orig} | {it.get('heat_text','')} | {ex} | {it.get('url','')}")
        lines.append("")
    rest = [t for t in ranked if t not in cn[:20] and t not in gl[:20]]
    if rest:
        lines.append(f"## 其余标题（{len(rest)} 条）")
        for t in rest:
            plats = ",".join(PLATFORM_CN.get(p, p) for p in t["platforms"])
            lines.append(f"- [{plats}] {t['title']}")
    path.write_text("\n".join(lines) + "\n", "utf-8")


def render(topics: list[dict], stats: dict, now: datetime, llm_status: str, top_n: int) -> str:
    ranked = sorted(topics, key=lambda t: t.get("score", 0), reverse=True)
    has_llm = any(t.get("llm") for t in topics)
    rec = [t for t in ranked if (not has_llm or (t.get("llm") and t["llm"].get("risk") != "高"
           and "不建议" not in (t["llm"].get("format") or "")))][:top_n]
    global_rec = [t for t in ranked if t.get("region") == "global"
                  and (not t.get("llm") or (t["llm"].get("risk") != "高" and "不建议" not in (t["llm"].get("format") or "")))][:10]
    risky = [t for t in ranked if t.get("llm") and (t["llm"].get("risk") == "高" or "不建议" in (t["llm"].get("format") or ""))]
    cross = [t for t in ranked if len(t["platforms"]) >= 2]
    d = now.strftime("%Y-%m-%d")
    plat_keys = [p for p in ["douyin", "bilibili", "zhihu", "x", "hackernews", "github", "producthunt", "reddit", "googletrends"] if stats.get(p)]
    plat_summary = "、".join(f"{PLATFORM_CN[p]} {stats[p]}" for p in plat_keys)
    out = [
        "---",
        f"date: {d}",
        f"generated_at: {now.strftime('%Y-%m-%d %H:%M')}",
        "type: 热点选题单",
        f"platforms: [{', '.join(PLATFORM_CN[p] for p in plat_keys)}]",
        f"total_items: {stats['total']}",
        f"topics: {len(topics)}",
        "tags: [选题, 热点监控]",
        "---",
        "",
        f"# {d} {'早报' if now.hour < 12 else '晚报'} · 热点选题单",
        "",
        f"> 抓取时间 {now.strftime('%H:%M')}（北京时间）｜原始条目 {stats['total']} 条（{plat_summary}）"
        f"→ 合并为 {len(topics)} 个话题，跨平台话题 {len(cross)} 个｜{llm_status}",
        "> 总分 = 热度(≤25) + 跨平台(≤15) + 赛道匹配(≤15) + 视频适配(≤45，AI评估) − 风险扣分（中10 / 高25）。AI 评估仅供参考，事实以原链接为准。",
        "> 交互视图：[[00收件箱/热点选题单/选题看板|Obsidian 选题看板]] ｜本地全量双语网页：`学习阅读资料/热点选题监控器/看板.html`",
        "",
        f"## 速览表 Top {len(rec)}",
        "",
        "| # | 总分 | 地区 | 话题 | 平台 | 形式 | 一句话角度 | 原链 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for i, t in enumerate(rec, 1):
        L = t.get("llm") or {}
        reg = {"cn": "国内", "global": "🌍全球", "both": "🔥内外"}[t.get("region", "cn")]
        plats = "、".join(PLATFORM_CN.get(p, p) for p in t["platforms"])
        p_url = views.primary_item(t).get("url", "")
        angle = md_escape(L.get("angle") or t.get("context_zh") or "")[:40]
        out.append(f"| {i} | **{t['score']}** | {reg} | {md_escape(t['title'])[:30]} | {plats} | {md_escape(L.get('format') or '—')} | {angle} | [打开]({p_url}) |")

    if global_rec:
        out += [
            "",
            f"## 🌍 全球信息差 Top {len(global_rec)}（海外热、国内未上榜）",
            "",
            "| 总分 | 中文意译 | 原文 | 平台 | 热度 | 原链 |",
            "|---|---|---|---|---|---|",
        ]
        for t in global_rec:
            it = views.primary_item(t)
            orig = md_escape(t.get("title_orig") or "")[:36]
            out.append(f"| **{t['score']}** | {md_escape(t['title'])[:32]} | {orig} | {'、'.join(PLATFORM_CN.get(p, p) for p in t['platforms'])} | {md_escape(it.get('heat_text'))} | [打开]({it.get('url','')}) |")

    out += ["", f"## 推荐选题详情 Top {len(rec)}", ""]
    for i, t in enumerate(rec, 1):
        L = t.get("llm") or {}
        plats = "、".join(PLATFORM_CN.get(p, p) for p in t["platforms"])
        reg = {"cn": "国内", "global": "🌍 全球", "both": "🔥 国内外"}[t.get("region", "cn")]
        out.append(f"### {i}. {md_escape(t['title'])}　**{t['score']} 分**（{reg}）")
        out.append("")
        if t.get("title_orig") and t["title_orig"] != t["title"]:
            out.append(f"- **原文**：{md_escape(t['title_orig'])}")
        if t.get("context_zh"):
            out.append(f"- **背景说明**：{md_escape(t['context_zh'])}")
        if L:
            out.append(f"- **是什么**：{md_escape(L.get('summary'))}")
            rr = md_escape(L.get('risk_reason'))
            out.append(f"- **建议形式**：{md_escape(L.get('format'))}｜**风险**：{L.get('risk')}" + (f"（{rr}）" if rr else ""))
            out.append(f"- **切入角度**：{md_escape(L.get('angle'))}")
            out.append(f"- **候选标题**：{md_escape(L.get('title_idea'))}")
            out.append(f"- **理由**：{md_escape(L.get('reason'))}")
        parts = "，".join(f"{k} {v}" for k, v in t["score_parts"].items())
        hits = t["rule"]["track_hits"]
        out.append(f"- **得分构成**：{parts}" + (f"｜命中赛道词：{'、'.join(hits[:6])}" if hits else ""))
        out.append(f"- **出现平台**：{plats}")
        for it in t["items"][:5]:
            out.append(f"    - [{PLATFORM_CN.get(it['platform'], it['platform'])}{it['kind']} #{it['rank']}]({it['url']}) {md_escape(it['title'])[:60]}｜{md_escape(it['heat_text'])}")
        out.append("")
    if cross:
        out += ["## 跨平台热点（≥2 个平台同时在榜）", "", "| 总分 | 话题 | 平台 | 风险 |", "|---|---|---|---|"]
        for t in cross[:20]:
            L = t.get("llm") or {}
            out.append(f"| {t.get('score')} | {md_escape(t['title'])[:40]} | {'、'.join(PLATFORM_CN.get(p, p) for p in t['platforms'])} | {L.get('risk', '未评估')} |")
        out.append("")
    if risky:
        out += ["## 热但不建议做（高风险或模型判断不适合）", "", "| 话题 | 原因 |", "|---|---|"]
        for t in risky[:15]:
            L = t["llm"]
            out.append(f"| [{md_escape(t['title'])[:40]}]({t['items'][0]['url']}) | {md_escape(L.get('risk_reason') or L.get('reason'))[:60]} |")
        out.append("")
    out += ["## 各平台原始榜单", ""]
    for p in plat_keys:
        rows = [(t, it) for t in topics for it in t["items"] if it["platform"] == p]
        rows.sort(key=lambda x: (x[1]["kind"], x[1]["rank"]))
        out += [f"<details><summary>{PLATFORM_CN[p]}（{len(rows)} 条）</summary>", "", "| 类型 | 排名 | 标题 | 热度 | 话题总分 |", "|---|---|---|---|---|"]
        for t, it in rows:
            disp = md_escape(t["title"] if t.get("title_zh") else it["title"])[:52]
            out.append(f"| {it['kind']} | {it['rank']} | [{disp}]({it['url']}) | {md_escape(it['heat_text'])} | {t.get('score')} |")
        out += ["", "</details>", ""]
    out.append("由 `学习阅读资料/热点选题监控器/monitor.py` 自动生成。")
    return "\n".join(out)


# ---------------------------------------------------------------- 主流程
def _resolve_obsidian_dir(cfg: dict, cloud: bool) -> Path:
    if cloud:
        return ROOT / "obsidian_out"
    env_dir = os.environ.get("OBSIDIAN_OUTPUT_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    cfg_dir = (cfg.get("obsidian_output_dir") or "").strip()
    if cfg_dir:
        return Path(cfg_dir)
    return ROOT / "obsidian_out"


def main() -> int:
    load_dotenv(ROOT / ".env")
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--no-translate", action="store_true")
    ap.add_argument("--no-deep", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--cloud", action="store_true", help="云端模式：启用 Reddit/Google Trends 并输出 docs/index.html 供 GitHub Pages")
    ap.add_argument("--rebuild-views", action="store_true", help="用最近一次保存的 topics 数据重建日报、Obsidian 看板和本地网页看板")
    ap.add_argument("--config", default=str(ROOT / "config.json"))
    args = ap.parse_args()
    is_cloud = args.cloud or os.environ.get("GITHUB_ACTIONS") == "true"
    cfg = json.loads(Path(args.config).read_text("utf-8"))
    now = datetime.now(TZ)

    if args.rebuild_views:
        t_files = sorted((ROOT / "data").glob("*/topics_*.json"))
        if not t_files:
            print("未找到历史 topics 数据，请先运行一次抓取。", file=sys.stderr)
            return 2
        tf = t_files[-1]
        day_str, stamp = tf.parent.name, tf.stem.replace("topics_", "")
        run_dt = datetime.strptime(f"{day_str} {stamp}", "%Y-%m-%d %H%M").replace(tzinfo=TZ)
        topics = json.loads(tf.read_text("utf-8"))
        sf = tf.parent / f"summary_{stamp}.json"
        old_s = json.loads(sf.read_text("utf-8")) if sf.exists() else {}
        stats = old_s.get("stats") or {"total": sum(len(t.get("items") or []) for t in topics)}
        llm_status = old_s.get("llm_status") or ""
        md = render(topics, stats, run_dt, llm_status, int(cfg.get("report_top_n", 15)))
        (tf.parent / f"选题单_{stamp}.md").write_text(md, "utf-8")
        write_brief(topics, run_dt, ROOT / "data" / "latest_brief.txt")
        od = _resolve_obsidian_dir(cfg, is_cloud)
        slot = "早报" if run_dt.hour < 12 else "晚报"
        out_path = od / f"{run_dt.strftime('%Y-%m-%d')}-{slot}-热点选题单.md"
        if not args.dry_run:
            od.mkdir(parents=True, exist_ok=True)
            out_path.write_text(md, "utf-8")
            base_info = views.sync_obsidian_base(topics, run_dt, od, int(cfg.get("card_top_n", 24)))
        else:
            base_info = None
        dash_info = views.build_dashboard(ROOT / "data", ROOT / "看板.html")
        (ROOT / "docs").mkdir(parents=True, exist_ok=True)
        (ROOT / "docs" / "index.html").write_text((ROOT / "看板.html").read_text("utf-8"), "utf-8")
        print(json.dumps({"rebuilt_from": str(tf), "obsidian_note": str(out_path) if not args.dry_run else None,
                          "obsidian_base": base_info, "dashboard": dash_info}, ensure_ascii=False, indent=2))
        return 0

    lim = cfg["limits"]
    proxy = (cfg.get("proxy") or os.environ.get("PROXY_URL") or os.environ.get("https_proxy") or os.environ.get("http_proxy") or "").strip()

    fetchers = [
        ("douyin", lambda: fetch_douyin(lim.get("douyin", 50))),
        ("bilibili", lambda: fetch_bilibili(lim.get("bilibili_popular", 50), lim.get("bilibili_hotword", 30))),
        ("zhihu", lambda: fetch_zhihu(lim.get("zhihu", 50))),
        ("x", lambda: fetch_x(lim.get("x", 30), proxy=proxy)),
        ("hackernews", lambda: fetch_hackernews(lim.get("hackernews", 30), proxy=proxy)),
        ("github", lambda: fetch_github(lim.get("github", 25))),
        ("producthunt", lambda: fetch_producthunt(lim.get("producthunt", 20), proxy=proxy)),
    ]
    if proxy or is_cloud:
        fetchers += [
            ("reddit", lambda: fetch_reddit(lim.get("reddit", 25), proxy=proxy)),
            ("googletrends", lambda: fetch_googletrends(lim.get("googletrends", 20), proxy=proxy)),
        ]

    items, errors = [], []
    for name, fn in fetchers:
        try:
            got = fn()
            if not got:
                errors.append(f"{PLATFORM_CN[name]} 返回 0 条")
            items += got
            print(f"[抓取] {PLATFORM_CN[name]}: {len(got)} 条", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{PLATFORM_CN[name]} 抓取失败：{e}")
            traceback.print_exc()
    if not items:
        print("所有平台抓取失败：" + "；".join(errors), file=sys.stderr)
        return 2

    stats = {"total": len(items)}
    for it in items:
        stats[it["platform"]] = stats.get(it["platform"], 0) + 1
    sizes: dict = {}
    for it in items:
        k = (it["platform"], it["kind"])
        sizes[k] = sizes.get(k, 0) + 1

    topics = cluster(items)
    lc = cfg.get("llm", {})

    trans_status = "未启用海外翻译"
    if lc.get("translate_enabled", True) and not args.no_translate:
        try:
            trans_status = translate_topics(topics, lc, ROOT / "data" / "trans_cache.json")
        except Exception as e:  # noqa: BLE001
            trans_status = f"海外翻译失败（保留原文）：{e}"

    for tp in topics:
        rule_score(tp, cfg["track_keywords"], sizes)

    llm_status = "未启用 AI 评估（仅规则分）"
    if lc.get("enabled") and not args.no_llm:
        cands = pick_candidates(topics, int(lc.get("max_candidates", 32)))
        try:
            llm_status = llm_score(cands, lc, cfg["account_profile"])
            cn_n = sum(1 for c in cands if c.get("region") != "global")
            gl_n = len(cands) - cn_n
            llm_status += f"（国内 {cn_n} + 全球 {gl_n}）"
        except Exception as e:  # noqa: BLE001
            llm_status = f"AI 评估失败，已退回规则分：{e}"
    for tp in topics:
        final_score(tp)

    deep_status = ""
    if lc.get("enabled") and not args.no_llm and not args.no_deep:
        try:
            deep_status = enricher.enrich_top_topics(
                topics, lc, call_llm_json, get_text, get_json,
                proxy=proxy, top_n=int(cfg.get("deep_top_n", 16)),
            )
        except Exception as e:  # noqa: BLE001
            deep_status = f"深度速读失败：{e}"

    status_parts = [trans_status, llm_status] + ([deep_status] if deep_status else [])
    status_line = "｜".join(status_parts)
    if errors:
        status_line += "｜⚠️ " + "；".join(errors)

    day_dir = ROOT / "data" / now.strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%H%M")
    (day_dir / f"raw_{stamp}.json").write_text(json.dumps(items, ensure_ascii=False, indent=1), "utf-8")
    (day_dir / f"topics_{stamp}.json").write_text(json.dumps(topics, ensure_ascii=False, indent=1), "utf-8")

    md = render(topics, stats, now, status_line, int(cfg.get("report_top_n", 15)))
    (day_dir / f"选题单_{stamp}.md").write_text(md, "utf-8")
    write_brief(topics, now, ROOT / "data" / "latest_brief.txt")

    out_path = None
    base_info = None
    if not args.dry_run:
        od = _resolve_obsidian_dir(cfg, is_cloud)
        od.mkdir(parents=True, exist_ok=True)
        slot = "早报" if now.hour < 12 else "晚报"
        out_path = od / f"{now.strftime('%Y-%m-%d')}-{slot}-热点选题单.md"
        out_path.write_text(md, "utf-8")
        base_info = views.sync_obsidian_base(topics, now, od, int(cfg.get("card_top_n", 24)))

    dash_info = views.build_dashboard(ROOT / "data", ROOT / "看板.html")
    (ROOT / "docs").mkdir(parents=True, exist_ok=True)
    (ROOT / "docs" / "index.html").write_text((ROOT / "看板.html").read_text("utf-8"), "utf-8")

    ranked = sorted(topics, key=lambda t: t.get("score", 0), reverse=True)
    def _rel(p: Path | str | None) -> str | None:
        if not p:
            return None
        try:
            return str(Path(p).resolve().relative_to(ROOT))
        except Exception:  # noqa: BLE001
            return Path(p).name

    summary = {
        "generated_at": now.isoformat(timespec="seconds"),
        "obsidian_note": _rel(out_path),
        "obsidian_base": {"selected": base_info["selected"], "created": base_info["created"], "updated": base_info["updated"]} if base_info else None,
        "dashboard": {"html_file": _rel(dash_info["html_file"]), "runs": dash_info["runs"]},
        "brief_file": "data/latest_brief.txt",
        "local_copy": _rel(day_dir / f"选题单_{stamp}.md"),
        "stats": stats, "topics": len(topics), "llm_status": status_line, "errors": errors,
        "top": [{"score": t["score"], "region": t.get("region"), "title": t["title"],
                 "title_orig": t.get("title_orig"), "platforms": t["platforms"],
                 "format": (t.get("llm") or {}).get("format"), "risk": (t.get("llm") or {}).get("risk"),
                 "angle": (t.get("llm") or {}).get("angle"), "url": views.primary_item(t).get("url")}
                for t in ranked if (t.get("llm") or {}).get("risk") != "高"][:12],
    }
    (day_dir / f"summary_{stamp}.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), "utf-8")
    (ROOT / "data" / "latest_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), "utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
