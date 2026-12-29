#!/usr/bin/env python3
"""高分选题深度内容提取与中文速读模块：
- GitHub：抓取 README（优先中文版 / 英文版）+ 提取真实演示动图/截图与官方演示/Release 链接
- Hacker News：抓取官方 Algolia 评论区高赞回复 + 原文网页摘要
- B站：补充完整视频简介与统计
- 通用网页：轻量提取 og:description / 正文前段
随后批量交给大模型（Gemini / Ollama）提炼成适合视频创作者的「中文深度速读」。
"""
from __future__ import annotations

import html as html_lib
import json
import re
import sys
import urllib.parse
from typing import Callable


BADGE_HOSTS = (
    "img.shields.io", "badge.svg", "trendshift.io/api/badge", "star-history.com",
    "shields.io", "travis-ci.", "codecov.io", "coveralls.io", "github.com/workflows",
    "actions/workflows", "badgen.net", "komarev.com", "visitor-badge",
)


def _strip_html(raw: str) -> str:
    s = re.sub(r"<(script|style|noscript|svg|header|footer|nav)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html_lib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def _resolve_gh_asset(src: str, owner_repo: str, branch: str) -> str:
    src = src.strip()
    if not src or src.startswith("data:"):
        return ""
    if src.startswith("http://") or src.startswith("https://"):
        if "github.com/" in src and "/blob/" in src:
            return src.replace("github.com/", "raw.githubusercontent.com/").replace("/blob/", "/")
        return src
    clean = src.lstrip("./")
    return f"https://raw.githubusercontent.com/{owner_repo}/{branch}/{clean}"


def _is_badge_url(u: str) -> bool:
    low = u.lower()
    if any(b in low for b in BADGE_HOSTS):
        return True
    if low.endswith(".svg") and ("badge" in low or "shield" in low or "logo" in low or "icon" in low):
        return True
    return False


def _extract_github(url: str, get_text: Callable, get_json: Callable, proxy: str = "") -> dict:
    m = re.search(r"github\.com/([^/?#]+/[^/?#]+)", url)
    if not m:
        return {}
    owner_repo = m.group(1).rstrip("/")
    readme_text = ""
    branch = "main"
    zh_link = ""

    # 优先拿英文 README（通常含最新完整演示图），同时检测是否有中文 README 链接
    for br in ("main", "master"):
        for fname in ("README.md", "readme.md"):
            try:
                txt = get_text(f"https://raw.githubusercontent.com/{owner_repo}/{br}/{fname}", timeout=10, proxy=proxy)
                if txt and len(txt) > 80:
                    readme_text = txt
                    branch = br
                    break
            except Exception:  # noqa: BLE001
                continue
        if readme_text:
            break

    if not readme_text:
        return {}

    # 检查是否存在简体中文 README
    m_zh = re.search(r'\((\./)?(README[\._-]zh[-_]?CN\.md)\)', readme_text, flags=re.I)
    if m_zh:
        zh_link = f"https://github.com/{owner_repo}/blob/{branch}/{m_zh.group(2)}"

    # 提取演示图片/动图（优先 .webp/.gif/.png/.jpg，过滤徽章）
    images: list[dict] = []
    seen_img: set[str] = set()
    # HTML <img src="..." alt="...">
    for tag in re.findall(r"<img\b[^>]*>", readme_text, flags=re.I):
        sm = re.search(r'src=["\']([^"\']+)["\']', tag, flags=re.I)
        if not sm:
            continue
        am = re.search(r'alt=["\']([^"\']*)["\']', tag, flags=re.I)
        resolved = _resolve_gh_asset(sm.group(1), owner_repo, branch)
        if not resolved or _is_badge_url(resolved) or resolved in seen_img:
            continue
        # 跳过纯横幅 banner 若后面有更好的实拍图（放后面排序）
        seen_img.add(resolved)
        images.append({"url": resolved, "alt": html_lib.unescape(am.group(1)).strip()[:100] if am else ""})
    # Markdown ![alt](src)
    for alt, src in re.findall(r"!\[([^\]]*)\]\(([^)\s]+)", readme_text):
        resolved = _resolve_gh_asset(src, owner_repo, branch)
        if not resolved or _is_badge_url(resolved) or resolved in seen_img:
            continue
        seen_img.add(resolved)
        images.append({"url": resolved, "alt": alt.strip()[:100]})

    # 动图（gif/webp）和非 banner 排前面，最多保留 4 张
    def _img_rank(im: dict) -> tuple:
        u = im["url"].lower()
        is_banner = "banner" in u or "logo" in u
        is_anim = u.endswith(".gif") or u.endswith(".webp")
        return (1 if is_banner else 0, 0 if is_anim else 1)

    images.sort(key=_img_rank)
    images = images[:4]

    # 提取官方演示视频 / Release / 官网链接
    extra_links: list[dict] = []
    if zh_link:
        extra_links.append({"label": "中文 README", "url": zh_link})
    seen_l: set[str] = {zh_link}
    for href, label in re.findall(r'<a[^>]*href=["\'](https?://[^"\']+)["\'][^>]*>(.*?)</a>', readme_text, flags=re.I | re.S):
        clean_l = re.sub(r"<[^>]+>", "", label).strip()
        if href in seen_l or any(b in href.lower() for b in BADGE_HOSTS):
            continue
        if any(k in href.lower() for k in ("/releases/tag/", "youtube.com", "youtu.be", "vimeo.com")) or any(
            k in clean_l.lower() for k in ("demo", "video", "film", "演示", "试玩", "在线")
        ):
            seen_l.add(href)
            extra_links.append({"label": (clean_l or "演示/版本")[:28], "url": href})
            if len(extra_links) >= 4:
                break

    # 清理 Markdown 文本给模型阅读
    clean_md = re.sub(r"<[^>]+>", " ", readme_text)
    clean_md = re.sub(r"```.*?```", " [代码示例略] ", clean_md, flags=re.S)
    clean_md = re.sub(r"\s+", " ", clean_md).strip()
    return {
        "source_text": f"[GitHub README ({owner_repo})]\n{clean_md[:3200]}",
        "media_images": images,
        "extra_links": extra_links,
    }


def _extract_hn(it: dict, get_text: Callable, get_json: Callable, proxy: str = "") -> dict:
    meta = it.get("meta") or {}
    hn_id = meta.get("hn_id")
    hn_url = meta.get("hn_url") or (f"https://news.ycombinator.com/item?id={hn_id}" if hn_id else "")
    parts = []
    extra_links = []
    if hn_url and hn_url != it.get("url"):
        extra_links.append({"label": "HN 讨论区", "url": hn_url})

    # 1. 抓原文网页（跳过 twitter/x/pdf 等反爬或二进制）
    ext_url = it.get("url") or ""
    if ext_url and not any(h in ext_url.lower() for h in ("twitter.com", "x.com", ".pdf", "youtube.com")):
        try:
            raw = get_text(ext_url, timeout=8, proxy=proxy)
            body = _strip_html(raw)
            if len(body) > 120:
                parts.append(f"[原文摘录]\n{body[:1800]}")
        except Exception:  # noqa: BLE001
            pass

    # 2. 抓 Algolia HN 高赞评论
    if hn_id:
        try:
            d = get_json(f"https://hn.algolia.com/api/v1/items/{hn_id}", timeout=10, proxy=proxy)
            if d.get("text"):
                parts.append("[帖主自述]\n" + _strip_html(d["text"])[:800])
            cmts = []
            for ch in (d.get("children") or [])[:12]:
                txt = _strip_html(ch.get("text") or "")
                if len(txt) >= 40:
                    author = ch.get("author") or "anon"
                    cmts.append(f"- @{author}: {txt[:260]}")
                if len(cmts) >= 6:
                    break
            if cmts:
                parts.append("[HN 高排评论]\n" + "\n".join(cmts))
        except Exception:  # noqa: BLE001
            pass

    return {"source_text": "\n\n".join(parts)[:3400], "media_images": [], "extra_links": extra_links}


def _extract_bilibili(it: dict, get_json: Callable) -> dict:
    m = re.search(r"/video/(BV[0-9A-Za-z]+)", it.get("url") or "")
    if not m:
        return {}
    bvid = m.group(1)
    try:
        d = get_json(f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}", timeout=10)
        data = d.get("data") or {}
        st = data.get("stat") or {}
        desc = (data.get("desc") or "").strip()
        up = (data.get("owner") or {}).get("name") or ""
        tname = data.get("tname") or ""
        dur = int(data.get("duration") or 0)
        text = (
            f"[B站视频详情] UP主：{up}｜分区：{tname}｜时长：{dur//60}分{dur%60}秒\n"
            f"数据：播放 {st.get('view', 0)} · 点赞 {st.get('like', 0)} · 投币 {st.get('coin', 0)} · "
            f"收藏 {st.get('favorite', 0)} · 转发 {st.get('share', 0)} · 评论 {st.get('reply', 0)}\n"
            f"完整简介：{desc[:1000]}"
        )
        return {"source_text": text, "media_images": [], "extra_links": []}
    except Exception:  # noqa: BLE001
        return {}


def _extract_web_generic(it: dict, get_text: Callable, proxy: str = "") -> dict:
    url = it.get("url") or ""
    if not url or any(h in url.lower() for h in ("douyin.com/search", "search.bilibili.com", "x.com/search", "zhihu.com")):
        return {}
    try:
        raw = get_text(url, timeout=8, proxy=proxy)
        og_desc = ""
        md = re.search(r'<meta[^>]+(?:property=["\']og:description["\']|name=["\']description["\'])[^>]+content=["\']([^"\']+)["\']', raw, flags=re.I)
        if md:
            og_desc = html_lib.unescape(md.group(1)).strip()
        body = _strip_html(raw)[:1200]
        parts = []
        if og_desc:
            parts.append(f"[页面简介] {og_desc}")
        if body and len(body) > 100:
            parts.append(f"[页面正文摘录] {body}")
        return {"source_text": "\n".join(parts)[:1800], "media_images": [], "extra_links": []}
    except Exception:  # noqa: BLE001
        return {}


def extract_topic_context(tp: dict, get_text: Callable, get_json: Callable, proxy: str = "") -> dict:
    """按话题主来源平台抓取深度原始材料。"""
    its = tp.get("items") or []
    if not its:
        return {"source_text": "", "media_images": [], "extra_links": []}
    it = its[0]
    plat = it.get("platform", "")
    url = it.get("url", "")
    res: dict = {}
    if plat == "github" or "github.com/" in url:
        res = _extract_github(url, get_text, get_json, proxy=proxy)
    elif plat == "hackernews":
        res = _extract_hn(it, get_text, get_json, proxy=proxy)
    elif plat == "bilibili" and "/video/BV" in url:
        res = _extract_bilibili(it, get_json)
    elif plat in ("producthunt", "googletrends", "reddit"):
        res = _extract_web_generic(it, get_text, proxy=proxy)

    # 补充已有摘要，保证知乎/抖音/B站热搜也有上下文
    base_parts = []
    if res.get("source_text"):
        base_parts.append(res["source_text"])
    for x in its[:3]:
        if x.get("excerpt") and x["excerpt"][:40] not in (res.get("source_text") or ""):
            base_parts.append(f"[{x.get('platform')} 摘要] {x['excerpt'][:300]}")
    return {
        "source_text": "\n".join(base_parts)[:3500],
        "media_images": res.get("media_images") or [],
        "extra_links": res.get("extra_links") or [],
    }


# ---------------------------------------------------------------- 深度中文速读
DEEP_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "one_liner": {"type": "string"},
                    "key_points": {"type": "array", "items": {"type": "string"}},
                    "debates": {"type": "array", "items": {"type": "string"}},
                    "hook_3s": {"type": "string"},
                    "visual_ideas": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["id", "one_liner", "key_points", "debates", "hook_3s", "visual_ideas"],
            },
        }
    },
    "required": ["items"],
}

DEEP_PROMPT = """你是一名中文 AI/科技自媒体主编。请根据下面每个话题抓取到的**真实原内容（README / 英文原文 / HN 评论 / 知乎摘要 / B站数据）**，为视频创作者提炼一份**中文深度速读卡片**，让创作者不用打开英文原网页或代码目录，30 秒就能看懂核心干货和拍视频的方法。

严格要求：
1. **只依据下面提供的真实材料提炼**，绝对不要编造具体数字、人物头衔或未提及的功能；如果材料只有简短标题/摘要，请在要点里老实标注「原始材料有限，建议点跨站搜索核实一手详情」。
2. `one_liner`：一句话中文讲透“这到底是什么、为什么火”（≤55字）。
3. `key_points`：3～4 条具体干货要点（优先提取实测数据、对比结果、核心机制、版本亮点，每条 ≤65字）。
4. `debates`：1～2 条评论区或行业的核心争议/正反观点（如材料里无评论或争议则给空数组 `[]`）。
5. `hook_3s`：一条可直接念出口的「开头 3 秒口播钩子」（有反差或悬念，不油腻，≤45字）。
6. `visual_ideas`：2～3 条具体的「画面/素材建议」（例如展示哪张对比图、录哪个演示环节、放哪组数据图，每条 ≤50字）。

按 JSON 输出 items 数组，每条含 id。

话题原始材料：
{materials}
"""


def enrich_top_topics(
    topics: list[dict],
    lc: dict,
    call_llm_json: Callable,
    get_text: Callable,
    get_json: Callable,
    proxy: str = "",
    top_n: int = 16,
) -> str:
    """对综合排名前 top_n（国内+全球均衡、非高风险/不建议做）的话题抓取原内容并生成中文深度速读。"""
    ranked = sorted(topics, key=lambda t: t.get("score", 0), reverse=True)

    def ok(t: dict) -> bool:
        L = t.get("llm") or {}
        return L.get("risk") != "高" and "不建议" not in (L.get("format") or "")

    cn = [t for t in ranked if t.get("region") != "global" and ok(t)]
    gl = [t for t in ranked if t.get("region") == "global" and ok(t)]
    half = top_n // 2
    targets: list[dict] = []
    seen: set[int] = set()
    for t in cn[:half] + gl[:top_n - len(cn[:half])]:
        if t["id"] not in seen:
            targets.append(t)
            seen.add(t["id"])
    for t in ranked:
        if len(targets) >= top_n:
            break
        if ok(t) and t["id"] not in seen:
            targets.append(t)
            seen.add(t["id"])

    if not targets:
        return "深度速读：无候选"

    # 1. 抓取真实原内容、演示图、补充链接
    extracted: dict[int, dict] = {}
    img_total = 0
    for tp in targets:
        info = extract_topic_context(tp, get_text, get_json, proxy=proxy)
        extracted[tp["id"]] = info
        img_total += len(info["media_images"])
    print(f"[深读] 已抓取 {len(targets)} 条原内容，提取演示图 {img_total} 张", file=sys.stderr)

    # 2. 分批让模型提炼中文速读
    bs = 8
    done, total_tok, used_model = 0, 0, ""
    for s in range(0, len(targets), bs):
        batch = targets[s:s + bs]
        blocks = []
        for tp in batch:
            ex = extracted[tp["id"]]
            it = tp["items"][0]
            head = f"[id={tp['id']}] 中文标题：{tp['title']}"
            if tp.get("title_orig") and tp["title_orig"] != tp["title"]:
                head += f"｜原文：{tp['title_orig']}"
            head += f"｜来源：{it.get('platform')} #{it.get('rank')} ({it.get('heat_text')})"
            src = ex["source_text"] or "（仅标题与热度，无更多正文）"
            blocks.append(head + "\n" + src)
        try:
            obj, used_model, tok = call_llm_json(
                DEEP_PROMPT.format(materials="\n\n---\n\n".join(blocks)),
                DEEP_SCHEMA,
                lc,
                role="score",
                temperature=0.2,
            )
            total_tok += tok
            got = {int(x["id"]): x for x in obj.get("items", []) if "id" in x}
        except Exception as e:  # noqa: BLE001
            print(f"[深读] 第 {s // bs + 1} 批失败：{e}", file=sys.stderr)
            continue
        for tp in batch:
            ex = extracted[tp["id"]]
            if tp["id"] in got:
                deep = dict(got[tp["id"]])
                deep.pop("id", None)
                deep["media_images"] = ex["media_images"]
                deep["extra_links"] = ex["extra_links"]
                deep["has_source"] = bool(ex["source_text"])
                tp["deep"] = deep
                done += 1
            elif ex["media_images"] or ex["extra_links"]:
                tp["deep"] = {
                    "one_liner": "",
                    "key_points": [],
                    "debates": [],
                    "hook_3s": "",
                    "visual_ideas": [],
                    "media_images": ex["media_images"],
                    "extra_links": ex["extra_links"],
                    "has_source": bool(ex["source_text"]),
                }
        print(f"[深读] 已生成速读 {min(s + bs, len(targets))}/{len(targets)}", file=sys.stderr)

    tok_s = f"，{total_tok} tok" if total_tok else ""
    return f"中文深读({used_model or 'llm'})：{done}/{len(targets)} 条，含 {img_total} 张演示图{tok_s}"
