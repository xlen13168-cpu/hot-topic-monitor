#!/usr/bin/env python3
"""数据展示生成模块：
1. Obsidian Bases 选题库（单条带属性双语卡片 + 选题看板.base + 入口页 选题看板.md），支持跨次去重与保留用户状态/笔记。
2. 本地单文件离线双语交互式网页看板（看板.html + data/dashboard_data.js），支持国内/全球切换、筛选、排序、详情抽屉与沙箱外链兜底。
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

PLATFORM_CN = {
    "douyin": "抖音",
    "bilibili": "B站",
    "zhihu": "知乎",
    "x": "X",
    "hackernews": "HN",
    "github": "GitHub",
    "producthunt": "PH",
    "reddit": "Reddit",
    "googletrends": "Google趋势",
}
GLOBAL_PLATFORMS = {"x", "hackernews", "github", "producthunt", "reddit", "googletrends"}
REGION_CN = {"cn": "国内", "global": "全球", "both": "国内外"}
NOTES_MARKER = "<!-- USER_NOTES_START: 以下为你的选题笔记，自动更新时保留 -->"
BASE_REL_CARDS = "00收件箱/热点选题单/条目"


# ---------------------------------------------------------------- 工具函数
def _norm_grams(text: str) -> set[str]:
    s = re.sub(r"[^\w\u4e00-\u9fff]", "", (text or "").lower()).replace("_", "")
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _similar(a: str, b: str) -> float:
    na = re.sub(r"[^\w\u4e00-\u9fff]", "", (a or "").lower())
    nb = re.sub(r"[^\w\u4e00-\u9fff]", "", (b or "").lower())
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if not re.search(r"[\u4e00-\u9fff]", a or "") and not re.search(r"[\u4e00-\u9fff]", b or ""):
        wa = {w for w in re.findall(r"[a-z0-9]{3,}", (a or "").lower())}
        wb = {w for w in re.findall(r"[a-z0-9]{3,}", (b or "").lower())}
        if len(wa & wb) < 2:
            return 0.0
        return len(wa & wb) / min(len(wa), len(wb))
    ga, gb = _norm_grams(a), _norm_grams(b)
    if len(ga) < 3 or len(gb) < 3 or len(ga & gb) < 3:
        return 0.0
    return len(ga & gb) / min(len(ga), len(gb))


def infer_region(tp: dict) -> str:
    if tp.get("region") in ("cn", "global", "both"):
        return tp["region"]
    plats = tp.get("platforms") or []
    has_g = any(p in GLOBAL_PLATFORMS for p in plats)
    has_c = any(p not in GLOBAL_PLATFORMS for p in plats)
    return "both" if (has_g and has_c) else ("global" if has_g else "cn")


def stable_topic_id(tp: dict) -> str:
    """为话题生成跨次稳定的 ID（对海外话题优先按 URL/原文生成，避免译文微调产生重复）。"""
    for it in tp.get("items") or []:
        u = it.get("url", "")
        meta = it.get("meta") or {}
        if meta.get("hn_id"):
            return f"hn_{meta['hn_id']}"
        m = re.search(r"zhihu\.com/question/(\d+)", u)
        if m:
            return f"zhihu_{m.group(1)}"
        m = re.search(r"bilibili\.com/video/(BV[0-9A-Za-z]+)", u)
        if m:
            return f"bili_{m.group(1)}"
        m = re.search(r"github\.com/([^/?#]+/[^/?#]+)", u)
        if m:
            return "gh_" + re.sub(r"[^a-zA-Z0-9_-]", "_", m.group(1).lower())[:40]
        m = re.search(r"producthunt\.com/products/([^/?#]+)", u)
        if m:
            return "ph_" + re.sub(r"[^a-zA-Z0-9_-]", "_", m.group(1).lower())[:40]
    raw = tp.get("title_orig") or tp.get("title") or ""
    norm = re.sub(r"[^\w\u4e00-\u9fff]", "", raw.lower())
    return "t_" + hashlib.sha1(norm.encode("utf-8")).hexdigest()[:10]


def primary_item(tp: dict) -> dict:
    pref = {"热榜问题": 0, "首页热榜": 0, "今日飙升": 1, "今日新品": 1, "热门视频": 2, "热搜词": 2, "美区热搜": 2}
    its = tp.get("items") or []
    return sorted(its, key=lambda x: (pref.get(x.get("kind", ""), 5), x.get("rank", 999)))[0]


def heat_summary(tp: dict) -> str:
    it = primary_item(tp)
    p = PLATFORM_CN.get(it.get("platform", ""), it.get("platform", ""))
    rank = it.get("rank", "")
    ht = (it.get("heat_text") or "").strip()
    base = f"{p} #{rank}" + (f" · {ht}" if ht else "")
    extra = len(tp.get("platforms") or []) - 1
    return f"{base}（+{extra}平台）" if extra > 0 else base


def yaml_str(val: str) -> str:
    s = (val or "").replace("\r", " ").replace("\n", " ").strip()
    return json.dumps(s, ensure_ascii=False)


def safe_filename(title: str, max_len: int = 28) -> str:
    s = re.sub(r'[\\/:*?"<>|#\[\]^]+', " ", title or "")
    s = re.sub(r"\s+", " ", s).strip(" .")
    if len(s) > max_len:
        s = s[:max_len].rstrip(" .")
    return s or "未命名话题"


def _parse_existing_card(path: Path) -> dict:
    text = path.read_text("utf-8")
    meta: dict = {}
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            for line in text[4:end].splitlines():
                m = re.match(r"^([a-zA-Z0-9_]+):\s*(.*)$", line)
                if not m:
                    continue
                k, v = m.group(1), m.group(2).strip()
                if v.startswith('"') and v.endswith('"'):
                    try:
                        v = json.loads(v)
                    except Exception:  # noqa: BLE001
                        v = v.strip('"')
                meta[k] = v
    notes = ""
    if NOTES_MARKER in text:
        notes = text.split(NOTES_MARKER, 1)[1].lstrip("\n")
    return {"path": path, "meta": meta, "notes": notes}


# ---------------------------------------------------------------- 1. Obsidian Bases
def _base_config() -> dict:
    return {
        "filters": {
            "and": [
                f'file.inFolder("{BASE_REL_CARDS}")',
                'file.ext == "md"',
            ]
        },
        "formulas": {
            "话题": 'file.asLink(if(note.title, note.title, file.name))',
            "平台": 'if(note.platform_count >= 2, "🔥 " + note.platforms.join("、"), note.platforms.join("、"))',
            "地区": 'if(note.region == "全球", "🌍 全球", if(note.region == "国内外", "🔥 内外", "国内"))',
            "等级": 'if(note.score >= 65, "🟢 强推", if(note.score >= 55, "🟡 可做", "⚪ 备选"))',
            "最近": 'date(note.last_seen).format("MM-DD HH:mm")',
        },
        "properties": {
            "note.status": {"displayName": "状态"},
            "note.score": {"displayName": "总分"},
            "formula.地区": {"displayName": "地区"},
            "formula.等级": {"displayName": "推荐"},
            "formula.话题": {"displayName": "话题"},
            "note.title_orig": {"displayName": "原文标题"},
            "formula.平台": {"displayName": "平台"},
            "note.heat_summary": {"displayName": "热度"},
            "note.format": {"displayName": "建议形式"},
            "note.risk": {"displayName": "风险"},
            "note.angle": {"displayName": "切入角度"},
            "note.primary_url": {"displayName": "原链接"},
            "formula.最近": {"displayName": "更新时间"},
            "note.latest_slot": {"displayName": "时段"},
        },
        "views": [
            {
                "type": "table",
                "name": "今日待看",
                "filters": {
                    "and": [
                        'note.status == "待看"',
                        'note.risk != "高"',
                        'note.format != "不建议做"',
                    ]
                },
                "order": [
                    "note.status",
                    "note.score",
                    "formula.地区",
                    "formula.话题",
                    "formula.平台",
                    "note.format",
                    "note.angle",
                    "note.heat_summary",
                    "note.primary_url",
                ],
                "sort": [
                    {"property": "note.latest_date", "direction": "DESC"},
                    {"property": "note.score", "direction": "DESC"},
                ],
                "columnSize": {
                    "note.status": 70,
                    "note.score": 64,
                    "formula.地区": 74,
                    "formula.话题": 260,
                    "formula.平台": 95,
                    "note.format": 112,
                    "note.angle": 290,
                    "note.heat_summary": 170,
                    "note.primary_url": 170,
                },
            },
            {
                "type": "table",
                "name": "🌍 全球信息差",
                "filters": {
                    "and": [
                        'note.risk != "高"',
                        'note.format != "不建议做"',
                    ],
                    "or": [
                        'note.region == "全球"',
                        'note.region == "国内外"',
                    ],
                },
                "order": [
                    "note.status",
                    "note.score",
                    "formula.话题",
                    "note.title_orig",
                    "formula.平台",
                    "note.format",
                    "note.angle",
                    "note.primary_url",
                ],
                "sort": [
                    {"property": "note.latest_date", "direction": "DESC"},
                    {"property": "note.score", "direction": "DESC"},
                ],
            },
            {
                "type": "table",
                "name": "跨平台热点",
                "filters": {
                    "and": [
                        "note.platform_count >= 2",
                    ]
                },
                "order": [
                    "note.status",
                    "note.score",
                    "formula.地区",
                    "formula.话题",
                    "formula.平台",
                    "note.risk",
                    "note.angle",
                    "formula.最近",
                    "note.primary_url",
                ],
                "sort": [
                    {"property": "note.last_seen", "direction": "DESC"},
                    {"property": "note.score", "direction": "DESC"},
                ],
            },
            {
                "type": "table",
                "name": "想做与制作中",
                "filters": {
                    "or": [
                        'note.status == "想做"',
                        'note.status == "写稿中"',
                        'note.status == "已做"',
                    ]
                },
                "order": [
                    "note.status",
                    "note.score",
                    "formula.地区",
                    "formula.话题",
                    "note.format",
                    "note.angle",
                    "note.primary_url",
                    "formula.最近",
                ],
                "sort": [
                    {"property": "note.last_seen", "direction": "DESC"},
                ],
            },
            {
                "type": "table",
                "name": "全部条目",
                "order": [
                    "formula.最近",
                    "note.latest_slot",
                    "formula.地区",
                    "note.status",
                    "note.score",
                    "formula.等级",
                    "formula.话题",
                    "formula.平台",
                    "note.format",
                    "note.risk",
                    "note.angle",
                ],
                "sort": [
                    {"property": "note.last_seen", "direction": "DESC"},
                    {"property": "note.score", "direction": "DESC"},
                ],
            },
        ],
    }


def _hub_markdown() -> str:
    return "\n".join([
        "---",
        "type: 选题看板入口",
        "tags: [选题, 热点监控]",
        "---",
        "",
        "# 热点选题看板（国内 + 全球）",
        "",
        "> 每天 08:30（早报）/ 18:00（晚报）自动更新，覆盖国内（抖音 / B站 / 知乎）与全球（X 美区 / Hacker News / GitHub Trending / Product Hunt 等）。在表格里把 `状态` 改为 **想做 / 写稿中 / 已做 / 跳过**，后续刷新会保留你的状态和笔记，不会覆盖。",
        "",
        "## 今日待看",
        "",
        "![[00收件箱/热点选题单/选题看板.base#今日待看]]",
        "",
        "## 🌍 全球信息差（海外热、国内未上榜）",
        "",
        "![[00收件箱/热点选题单/选题看板.base#🌍 全球信息差]]",
        "",
        "## 想做与制作中",
        "",
        "![[00收件箱/热点选题单/选题看板.base#想做与制作中]]",
        "",
        "## 跨平台热点",
        "",
        "![[00收件箱/热点选题单/选题看板.base#跨平台热点]]",
        "",
        "- 直接打开完整多视图表：[[00收件箱/热点选题单/选题看板.base|选题看板.base]]",
        "- 原始全量双语刷榜可用本地网页：`学习阅读资料/热点选题监控器/看板.html`",
        "",
    ])


def _render_card(tp: dict, tid: str, now: datetime, status: str, first_seen: str, user_notes: str) -> str:
    L = tp.get("llm") or {}
    r = tp.get("rule") or {}
    p_item = primary_item(tp)
    plats_cn = [PLATFORM_CN.get(p, p) for p in tp.get("platforms") or []]
    reg_code = infer_region(tp)
    reg_cn = REGION_CN.get(reg_code, "国内")
    slot = "早报" if now.hour < 12 else "晚报"
    d = now.strftime("%Y-%m-%d")
    ts = now.isoformat(timespec="seconds")
    video_score = tp.get("score_parts", {}).get("视频适配")
    if not isinstance(video_score, (int, float)):
        video_score = ""
    fmt = L.get("format") or "待评估"
    risk = L.get("risk") or "未评估"
    angle = L.get("angle") or tp.get("context_zh") or ""
    title_idea = L.get("title_idea") or ""
    summary = L.get("summary") or ""
    reason = L.get("reason") or ""
    risk_reason = L.get("risk_reason") or ""
    title_orig = tp.get("title_orig") or ""
    if title_orig == tp.get("title", ""):
        title_orig = ""
    context_zh = tp.get("context_zh") or ""
    hs = heat_summary(tp)
    hits = r.get("track_hits") or []

    lines = [
        "---",
        f"topic_id: {yaml_str(tid)}",
        f"title: {yaml_str(tp.get('title', ''))}",
        f"title_orig: {yaml_str(title_orig)}",
        f"region: {yaml_str(reg_cn)}",
        f"status: {yaml_str(status)}",
        f"score: {tp.get('score', 0)}",
        f"rule_score: {tp.get('pre_score', 0)}",
        f"video_score: {video_score}",
        f"platforms: [{', '.join(yaml_str(x) for x in plats_cn)}]",
        f"platform_count: {len(plats_cn)}",
        f"heat_summary: {yaml_str(hs)}",
        f"format: {yaml_str(fmt)}",
        f"risk: {yaml_str(risk)}",
        f"angle: {yaml_str(angle)}",
        f"title_idea: {yaml_str(title_idea)}",
        f"primary_url: {yaml_str(p_item.get('url', ''))}",
        f"first_seen: {first_seen}",
        f"last_seen: {yaml_str(ts)}",
        f"latest_date: {d}",
        f"latest_slot: {yaml_str(slot)}",
        "tags: [选题卡片, 热点监控]",
        "---",
        "",
        f"# {tp.get('title', '')}",
        "",
        f"> **总分 {tp.get('score', 0)}** ｜{reg_cn}｜{'、'.join(plats_cn)}｜{hs}｜建议形式：**{fmt}**｜风险：**{risk}**"
        + (f"（{risk_reason}）" if risk_reason else ""),
        "",
    ]
    if title_orig:
        lines.append(f"- **原文标题**：{title_orig}")
    if context_zh:
        lines.append(f"- **背景说明**：{context_zh}")
    if summary:
        lines.append(f"- **是什么**：{summary}")
    if angle:
        lines.append(f"- **切入角度**：{angle}")
    if title_idea:
        lines.append(f"- **候选标题**：{title_idea}")
    if reason:
        lines.append(f"- **打分理由**：{reason}")
    parts = "，".join(f"{k} {v}" for k, v in (tp.get("score_parts") or {}).items())
    if parts:
        lines.append(f"- **得分构成**：{parts}" + (f"｜命中赛道词：{'、'.join(hits[:8])}" if hits else ""))
    if L:
        lines.append(
            f"- **AI 分项**：画面素材 {L.get('visual', '-')}/10 · 解读空间 {L.get('insight', '-')}/10 · "
            f"受众传播 {L.get('audience', '-')}/10 · 账号契合 {L.get('fit', '-')}/10 · 时效 {L.get('timeliness', '-')}/5"
        )
    D = tp.get("deep") or {}
    if D:
        lines += ["", "## 中文深度速读", ""]
        if D.get("one_liner"):
            lines.append(f"> {D['one_liner']}")
            lines.append("")
        if D.get("key_points"):
            lines.append("**核心干货要点**")
            for pt in D["key_points"]:
                lines.append(f"- {pt}")
            lines.append("")
        if D.get("debates"):
            lines.append("**评论区 / 行业观点**")
            for db in D["debates"]:
                lines.append(f"- {db}")
            lines.append("")
        if D.get("hook_3s"):
            lines.append(f"- **开头 3 秒钩子**：{D['hook_3s']}")
        if D.get("visual_ideas"):
            lines.append("- **画面与素材建议**：" + "；".join(D["visual_ideas"]))
        if D.get("extra_links"):
            lines.append("- **快捷资料**：" + " · ".join(f"[{x['label']}]({x['url']})" for x in D["extra_links"]))
        if D.get("media_images"):
            lines.append("")
            for im in D["media_images"][:3]:
                lines.append(f"![{im.get('alt') or '演示图'}]({im['url']})")
    lines += ["", "## 来源链接", ""]
    for it in tp.get("items") or []:
        p = PLATFORM_CN.get(it.get("platform", ""), it.get("platform", ""))
        lines.append(f"- [{p}{it.get('kind', '')} #{it.get('rank', '')}]({it.get('url', '')}) {it.get('title', '')}｜{it.get('heat_text', '')}")
        if (it.get("meta") or {}).get("hn_url") and (it["meta"]["hn_url"] != it.get("url")):
            lines.append(f"  - [HN 讨论区]({it['meta']['hn_url']})")
        if it.get("excerpt"):
            lines.append(f"  > {it['excerpt'][:200]}")
    lines += [
        "",
        "## 我的脚本 / 选题笔记",
        "",
        NOTES_MARKER,
        user_notes.rstrip() if user_notes.strip() else "",
        "",
    ]
    return "\n".join(lines)


def sync_obsidian_base(topics: list[dict], now: datetime, obsidian_dir: Path, card_top_n: int = 24) -> dict:
    """将高分推荐（国内 + 全球均衡）+ 跨平台话题同步为 Obsidian Bases 单条卡片，保留用户修改的状态与笔记。"""
    obsidian_dir.mkdir(parents=True, exist_ok=True)
    cards_dir = obsidian_dir / "条目"
    cards_dir.mkdir(parents=True, exist_ok=True)

    existing = []
    for f in sorted(cards_dir.glob("*.md")):
        try:
            existing.append(_parse_existing_card(f))
        except Exception:  # noqa: BLE001
            continue

    ranked = sorted(topics, key=lambda t: t.get("score", 0), reverse=True)
    has_llm = any(t.get("llm") for t in ranked)

    def eligible(t: dict) -> bool:
        L = t.get("llm") or {}
        if has_llm:
            return bool(L) and L.get("risk") != "高" and "不建议" not in (L.get("format") or "")
        return True

    cn_el = [t for t in ranked if infer_region(t) != "global" and eligible(t)]
    gl_el = [t for t in ranked if infer_region(t) == "global" and eligible(t)]
    half = card_top_n // 2
    selected: list[dict] = []
    selected_ids: set[int] = set()

    for t in (cn_el[:half] + gl_el[:card_top_n - len(cn_el[:half])]):
        if t["id"] not in selected_ids:
            selected.append(t)
            selected_ids.add(t["id"])
    # 补足到 card_top_n
    for t in ranked:
        if len(selected) >= card_top_n:
            break
        if eligible(t) and t["id"] not in selected_ids:
            selected.append(t)
            selected_ids.add(t["id"])
    # 跨平台话题全部入库
    for t in ranked:
        if len(t.get("platforms") or []) >= 2 and t["id"] not in selected_ids:
            selected.append(t)
            selected_ids.add(t["id"])

    created, updated = 0, 0
    for tp in selected:
        tid = stable_topic_id(tp)
        p_url = primary_item(tp).get("url", "")
        title = tp.get("title", "")
        title_orig = tp.get("title_orig") or title

        matched = None
        for ex in existing:
            em = ex["meta"]
            if em.get("topic_id") == tid or (p_url and em.get("primary_url") == p_url):
                matched = ex
                break
            if em.get("title") and _similar(title, str(em["title"])) >= 0.65:
                matched = ex
                break
            if em.get("title_orig") and _similar(title_orig, str(em["title_orig"])) >= 0.65:
                matched = ex
                break

        if matched:
            status = str(matched["meta"].get("status") or "待看")
            first_seen = str(matched["meta"].get("first_seen") or now.strftime("%Y-%m-%d"))
            notes = matched["notes"]
            target_path = matched["path"]
            updated += 1
        else:
            status = "待看"
            first_seen = now.strftime("%Y-%m-%d")
            notes = ""
            base_name = f"{now.strftime('%Y%m%d')}-{safe_filename(title)}"
            target_path = cards_dir / f"{base_name}.md"
            if target_path.exists():
                target_path = cards_dir / f"{base_name}-{tid[-4:]}.md"
            created += 1

        content = _render_card(tp, tid, now, status, first_seen, notes)
        target_path.write_text(content, "utf-8")
        if not matched:
            existing.append({"path": target_path, "meta": {"topic_id": tid, "title": title, "title_orig": title_orig, "primary_url": p_url, "status": status, "first_seen": first_seen}, "notes": notes})

    base_path = obsidian_dir / "选题看板.base"
    base_path.write_text(json.dumps(_base_config(), ensure_ascii=False, indent=2) + "\n", "utf-8")

    hub_path = obsidian_dir / "选题看板.md"
    hub_path.write_text(_hub_markdown(), "utf-8")

    return {
        "base_file": str(base_path),
        "hub_file": str(hub_path),
        "cards_dir": str(cards_dir),
        "selected": len(selected),
        "created": created,
        "updated": updated,
    }


# ---------------------------------------------------------------- 2. 本地双语交互式 HTML 看板
HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>热点选题看板 · 国内 + 全球</title>
<style>
  :root {
    --bg: #f6f6f3;
    --panel: #ffffff;
    --panel-muted: #fafaf8;
    --line: #e7e5df;
    --line-strong: #d5d2c9;
    --text: #1c1b18;
    --muted: #6b685f;
    --subtle: #969287;
    --accent: #1d4ed8;
    --accent-soft: #eff6ff;
    --green: #15803d;
    --green-soft: #ecfdf3;
    --amber: #b45309;
    --amber-soft: #fffbeb;
    --red: #b91c1c;
    --red-soft: #fef2f2;
    --radius: 10px;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; background: var(--bg); color: var(--text); font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif; font-size: 14px; line-height: 1.5; }
  button, select, input { font: inherit; color: inherit; }
  a { color: var(--accent); text-decoration: none; }
  a:hover { text-decoration: underline; }

  /* 顶栏 */
  .topbar { position: sticky; top: 0; z-index: 20; background: rgba(255,255,255,0.94); backdrop-filter: blur(10px); border-bottom: 1px solid var(--line); padding: 12px 20px; display: flex; flex-wrap: wrap; align-items: center; gap: 10px 14px; }
  .brand { display: flex; align-items: baseline; gap: 8px; margin-right: 4px; }
  .brand h1 { margin: 0; font-size: 17px; font-weight: 700; letter-spacing: -0.01em; }
  .brand span { font-size: 12px; color: var(--muted); }
  .run-select { padding: 6px 10px; border: 1px solid var(--line-strong); border-radius: 8px; background: var(--panel); font-size: 13px; cursor: pointer; }
  .kpis { display: flex; flex-wrap: wrap; gap: 6px; margin-left: auto; align-items: center; }
  .kpi { background: var(--panel-muted); border: 1px solid var(--line); border-radius: 8px; padding: 4px 9px; font-size: 12px; color: var(--muted); }
  .kpi b { color: var(--text); font-weight: 600; margin-left: 4px; }
  .btn { padding: 6px 11px; border-radius: 8px; border: 1px solid var(--line-strong); background: var(--panel); cursor: pointer; font-size: 12.5px; font-weight: 500; transition: all .12s; }
  .btn:hover { background: var(--panel-muted); border-color: #b8b4a8; }
  .btn-primary { background: #1c1b18; color: #fff; border-color: #1c1b18; }
  .btn-primary:hover { background: #33312b; border-color: #33312b; }

  /* 筛选条 */
  .filters { background: var(--panel); border-bottom: 1px solid var(--line); padding: 10px 20px; display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; }
  .seg { display: inline-flex; background: var(--bg); padding: 3px; border-radius: 8px; border: 1px solid var(--line); }
  .seg button { border: 0; background: transparent; padding: 4px 9px; border-radius: 6px; font-size: 12.5px; color: var(--muted); cursor: pointer; white-space: nowrap; }
  .seg button.active { background: var(--panel); color: var(--text); font-weight: 600; box-shadow: 0 1px 2px rgba(0,0,0,.06); }
  .chips { display: inline-flex; flex-wrap: wrap; gap: 5px; }
  .chip { border: 1px solid var(--line); background: var(--panel); padding: 3px 9px; border-radius: 999px; font-size: 12px; color: var(--muted); cursor: pointer; }
  .chip.active { background: #1c1b18; color: #fff; border-color: #1c1b18; }
  .search { padding: 5px 10px; border: 1px solid var(--line-strong); border-radius: 8px; min-width: 180px; font-size: 13px; background: var(--panel); }
  .toggle { display: inline-flex; align-items: center; gap: 6px; font-size: 12.5px; color: var(--muted); cursor: pointer; user-select: none; }
  .sort-sel { padding: 5px 8px; border: 1px solid var(--line-strong); border-radius: 8px; font-size: 12.5px; background: var(--panel); margin-left: auto; }

  /* 主体双栏 */
  .main { display: grid; grid-template-columns: minmax(0, 1.45fr) minmax(340px, 0.95fr); gap: 16px; padding: 16px 20px 40px; max-width: 1580px; margin: 0 auto; align-items: start; }
  .inline-detail { display: none; }
  @media (max-width: 1080px) {
    .main { grid-template-columns: 1fr; padding: 12px 14px 36px; }
    .detail { display: none; }
    .inline-detail { display: block; border-top: 1px dashed var(--line-strong); background: #fcfcfa; padding: 14px 16px 16px; }
  }

  /* 列表区 */
  .list-card { background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius); overflow: hidden; }
  .list-head { display: flex; justify-content: space-between; align-items: center; padding: 10px 14px; border-bottom: 1px solid var(--line); background: var(--panel-muted); font-size: 12px; color: var(--muted); }
  .list-head kbd { background: #fff; border: 1px solid var(--line-strong); border-radius: 4px; padding: 0 5px; font-size: 11px; color: var(--text); }
  .row-wrap { border-bottom: 1px solid var(--line); }
  .row-wrap:last-child { border-bottom: 0; }
  .row { display: grid; grid-template-columns: 58px 54px minmax(0, 1fr) 150px 108px 36px; gap: 10px; align-items: center; padding: 11px 14px; cursor: pointer; transition: background .1s; }
  .row:hover { background: #faf9f5; }
  .row.selected { background: #f0f5ff; box-shadow: inset 3px 0 0 var(--accent); }
  .row.is-skipped { opacity: 0.48; }
  .mobile-meta { display: none; }
  .acts { display: flex; gap: 4px; }
  .icon-btn { width: 26px; height: 26px; border-radius: 6px; border: 1px solid var(--line); background: #fff; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; font-size: 13px; color: var(--muted); }
  .icon-btn:hover { border-color: var(--line-strong); color: var(--text); }
  .icon-btn.star.on { background: #fef3c7; border-color: #f59e0b; color: #b45309; }
  .icon-btn.skip.on { background: #f3f4f6; border-color: #9ca3af; color: #374151; }

  .score-badge { text-align: center; font-weight: 700; font-size: 13.5px; padding: 4px 0; border-radius: 7px; font-variant-numeric: tabular-nums; }
  .s-high { background: var(--green-soft); color: var(--green); }
  .s-mid { background: var(--amber-soft); color: var(--amber); }
  .s-low { background: #f3f2ee; color: var(--muted); }
  .s-risk { background: var(--red-soft); color: var(--red); }

  .topic-title { font-weight: 600; font-size: 14px; color: var(--text); display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .topic-orig { font-size: 11.5px; color: var(--subtle); margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .topic-angle { font-size: 12.5px; color: var(--muted); margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .topic-tags { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 4px; }
  .pill { display: inline-flex; align-items: center; padding: 1px 7px; border-radius: 999px; font-size: 11px; font-weight: 500; border: 1px solid transparent; }
  .p-douyin { background: #18181b; color: #fff; }
  .p-bilibili { background: #fce7f3; color: #be185d; border-color: #fbcfe8; }
  .p-zhihu { background: #dbeafe; color: #1d4ed8; border-color: #bfdbfe; }
  .p-x { background: #0f172a; color: #f8fafc; }
  .p-hackernews { background: #fff7ed; color: #c2410c; border-color: #fed7aa; }
  .p-github { background: #f1f5f9; color: #1e293b; border-color: #cbd5e1; }
  .p-producthunt { background: #fef2f2; color: #c81e1e; border-color: #fecaca; }
  .p-reddit { background: #fff1f2; color: #be123c; border-color: #fecdd3; }
  .p-googletrends { background: #eff6ff; color: #1d4ed8; border-color: #bfdbfe; }
  .p-global { background: #ecfeff; color: #0e7490; border-color: #a5f3fc; font-weight: 600; }
  .p-cross { background: #ffedd5; color: #c2410c; border-color: #fed7aa; font-weight: 600; }
  .p-kw { background: #f3f2ee; color: #57534e; }
  .p-fmt { background: #f5f5f4; color: #44403c; border-color: var(--line); white-space: nowrap; }
  .p-risk-中 { background: var(--amber-soft); color: var(--amber); border-color: #fde68a; }
  .p-risk-高 { background: var(--red-soft); color: var(--red); border-color: #fecaca; }
  .p-rule { background: #f3f4f6; color: #6b7280; }
  .p-deep { background: #f0fdf4; color: #166534; border-color: #bbf7d0; }
  .p-seen { background: #eef2ff; color: #4338ca; border-color: #c7d2fe; font-weight: 600; }
  .p-time { background: #f5f5f4; color: #78716c; border-color: #e7e5e4; }
  .win-seg { display: inline-flex; background: var(--bg); padding: 3px; border-radius: 8px; border: 1px solid var(--line); }
  .win-seg button { border: 0; background: transparent; padding: 4px 9px; border-radius: 6px; font-size: 12.5px; color: var(--muted); cursor: pointer; white-space: nowrap; }
  .win-seg button.active { background: #1c1b18; color: #fff; font-weight: 600; }
  .d-trace { font-size: 12px; color: #4338ca; background: #eef2ff; border: 1px solid #c7d2fe; border-radius: 7px; padding: 5px 9px; margin-top: 6px; display: inline-block; }

  .deep-card { background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 10px; padding: 12px 14px; margin-bottom: 12px; }
  .deep-head { display: flex; justify-content: space-between; align-items: center; font-size: 12.5px; font-weight: 700; color: #0f172a; margin-bottom: 8px; }
  .deep-one { font-size: 13.5px; font-weight: 600; color: #1e293b; margin-bottom: 8px; line-height: 1.5; }
  .deep-ul { margin: 4px 0 8px 18px; padding: 0; font-size: 13px; color: #334155; }
  .deep-ul li { margin-bottom: 4px; }
  .deep-sub { font-size: 11.5px; font-weight: 600; color: var(--muted); margin: 8px 0 4px; display: flex; justify-content: space-between; align-items: center; }
  .hook-box { background: #fffbeb; border: 1px solid #fde68a; border-radius: 8px; padding: 8px 10px; font-size: 13px; color: #92400e; font-weight: 500; }
  .media-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 8px; margin: 8px 0 10px; }
  .media-thumb { display: block; border: 1px solid var(--line); border-radius: 8px; overflow: hidden; background: #fff; }
  .media-thumb img { width: 100%; height: 130px; object-fit: cover; display: block; }
  .media-thumb span { display: block; font-size: 11px; color: var(--muted); padding: 4px 6px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .quick-links { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
  .qlink { display: inline-flex; align-items: center; gap: 4px; padding: 4px 9px; border-radius: 7px; border: 1px solid var(--line-strong); background: #fff; font-size: 12px; color: var(--text); text-decoration: none; }
  .qlink:hover { border-color: var(--accent); color: var(--accent); background: var(--accent-soft); text-decoration: none; }

  .col-plat { font-size: 12px; color: var(--muted); }
  .col-plat .heat { margin-top: 3px; font-size: 11.5px; color: var(--subtle); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .col-fmt { display: flex; flex-direction: column; gap: 4px; align-items: flex-start; }
  .ext-link { width: 30px; height: 30px; border-radius: 7px; border: 1px solid var(--line); display: inline-flex; align-items: center; justify-content: center; color: var(--muted); background: #fff; font-size: 14px; }
  .ext-link:hover { border-color: var(--accent); color: var(--accent); text-decoration: none; background: var(--accent-soft); }

  /* 右侧详情 */
  .detail { position: sticky; top: 72px; max-height: calc(100vh - 88px); overflow-y: auto; background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius); padding: 18px 20px; }
  .detail-empty { text-align: center; color: var(--subtle); padding: 60px 20px; }
  .d-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
  .d-title { margin: 0; font-size: 16.5px; line-height: 1.4; }
  .d-orig { font-size: 12.5px; color: var(--muted); margin-top: 4px; word-break: break-word; }
  .d-status-bar { display: flex; gap: 6px; margin: 12px 0 14px; flex-wrap: wrap; }
  .d-box { background: var(--panel-muted); border: 1px solid var(--line); border-radius: 8px; padding: 10px 12px; margin-bottom: 10px; }
  .d-label { font-size: 11.5px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: .03em; display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; }
  .copy-btn { border: 0; background: transparent; color: var(--accent); font-size: 12px; cursor: pointer; padding: 0 4px; }
  .copy-btn:hover { text-decoration: underline; }
  .risk-banner { padding: 8px 12px; border-radius: 8px; font-size: 12.5px; margin-bottom: 12px; }
  .risk-banner.中 { background: var(--amber-soft); color: var(--amber); border: 1px solid #fde68a; }
  .risk-banner.高 { background: var(--red-soft); color: var(--red); border: 1px solid #fecaca; }

  .bars { display: grid; gap: 7px; margin-top: 6px; }
  .bar-row { display: grid; grid-template-columns: 70px 1fr 48px; align-items: center; gap: 8px; font-size: 12px; }
  .bar-track { height: 7px; background: #eceae4; border-radius: 999px; overflow: hidden; }
  .bar-fill { height: 100%; background: #1c1b18; border-radius: 999px; }
  .bar-fill.good { background: var(--green); }
  .bar-fill.warn { background: var(--red); }
  .sub-grid { display: grid; grid-template-columns: repeat(5, 1fr); gap: 6px; margin-top: 8px; }
  .sub-item { background: #fff; border: 1px solid var(--line); border-radius: 6px; padding: 5px 4px; text-align: center; font-size: 11px; color: var(--muted); }
  .sub-item b { display: block; font-size: 13.5px; color: var(--text); }

  .src-item { padding: 9px 10px; border: 1px solid var(--line); border-radius: 8px; background: #fff; margin-bottom: 8px; }
  .src-top { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; font-size: 12px; color: var(--muted); }
  .src-title { margin-top: 4px; font-weight: 500; font-size: 13px; }
  .src-excerpt { margin-top: 4px; font-size: 12px; color: var(--muted); background: var(--panel-muted); padding: 6px 8px; border-radius: 6px; word-break: break-word; }
  .url-fallback { display: flex; gap: 6px; align-items: center; margin-bottom: 10px; padding: 6px 8px; background: var(--accent-soft); border: 1px solid #bfdbfe; border-radius: 8px; font-size: 12px; }
  .url-fallback input { flex: 1; border: 1px solid #93c5fd; border-radius: 6px; padding: 4px 8px; background: #fff; font-size: 12px; min-width: 0; }
  .toast { position: fixed; bottom: 20px; left: 50%; transform: translateX(-50%); background: #1c1b18; color: #fff; padding: 8px 16px; border-radius: 999px; font-size: 13px; opacity: 0; pointer-events: none; transition: opacity .2s; z-index: 99; max-width: 90vw; text-align: center; }
  .toast.show { opacity: 1; }
  .empty-state { padding: 48px 20px; text-align: center; color: var(--muted); }
  @media (max-width: 820px) {
    .row { grid-template-columns: 52px 48px minmax(0,1fr) 32px; gap: 8px; padding: 10px 12px; }
    .col-plat, .col-fmt { display: none; }
    .mobile-meta { display: inline-flex; flex-wrap: wrap; gap: 4px; align-items: center; }
    .list-head .kbd-hint { display: none; }
  }
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <h1>热点选题看板</h1>
    <span>国内 + 全球双语</span>
  </div>
  <div class="win-seg" id="winSeg" title="合并多个时间段并自动去重，按窗口内最高分排序">
    <button data-v="latest">最新</button>
    <button data-v="24h">24h</button>
    <button data-v="48h" class="active">2天</button>
    <button data-v="72h">3天</button>
    <button data-v="all">全部</button>
  </div>
  <select id="runSelect" class="run-select" title="也可切换查看某一次单次抓取快照"></select>
  <div class="kpis" id="kpis"></div>
  <button class="btn btn-primary" id="exportStarred">导出「想做」清单</button>
</header>

<section class="filters">
  <div class="seg" id="regionSeg">
    <button data-v="all" class="active">全部地区</button>
    <button data-v="cn">国内</button>
    <button data-v="global">🌍 全球</button>
  </div>
  <div class="seg" id="statusSeg">
    <button data-v="all" class="active">全部</button>
    <button data-v="todo">待看</button>
    <button data-v="star">⭐ 想做</button>
    <button data-v="skip">已跳过</button>
  </div>
  <div class="chips" id="platChips"></div>
  <select id="fmtSelect" class="run-select" style="padding:5px 8px;font-size:12.5px">
    <option value="all">全部形式</option>
    <option value="llm">仅 AI 已评估</option>
    <option value="3-5">3-5分钟解读</option>
    <option value="60">60秒竖屏快讯</option>
  </select>
  <label class="toggle"><input type="checkbox" id="hideRisk" checked> 隐藏高风险与不建议做</label>
  <input id="searchInput" class="search" type="search" placeholder="搜索中文/原文/角度/关键词…">
  <select id="sortSelect" class="sort-sel">
    <option value="score">综合总分 ↓</option>
    <option value="seen">持续在榜 ↓</option>
    <option value="recent">最新出现 ↓</option>
    <option value="video">视频适配分 ↓</option>
    <option value="heat">热度分 ↓</option>
    <option value="cross">跨平台优先</option>
  </select>
</section>

<main class="main">
  <section class="list-card">
    <div class="list-head">
      <span id="listCount">加载中…</span>
      <span class="kbd-hint">快捷键：<kbd>↑</kbd><kbd>↓</kbd> 切换 · <kbd>S</kbd> 想做 · <kbd>X</kbd> 跳过 · <kbd>O</kbd> 打开原链</span>
    </div>
    <div id="listBody"></div>
  </section>
  <aside class="detail" id="detailPane">
    <div class="detail-empty">点击左侧任意话题查看详情与得分拆解</div>
  </aside>
</main>
<div class="toast" id="toast"></div>

<script>window.__HOT_MONITOR_DATA__ = __INLINE_DATA__;</script>
<script>
(() => {
  const DATA = window.__HOT_MONITOR_DATA__ || { runs: [] };
  const P_CN = { douyin:"抖音", bilibili:"B站", zhihu:"知乎", x:"X", hackernews:"HN", github:"GitHub", producthunt:"PH", reddit:"Reddit", googletrends:"Google趋势" };
  const P_ORDER = ["douyin","bilibili","zhihu","x","hackernews","github","producthunt","reddit","googletrends"];
  const STORE_KEY = "hot_topic_monitor_states_v1";
  let states = {};
  try { states = JSON.parse(localStorage.getItem(STORE_KEY) || "{}"); } catch {}

  const st = {
    mode: "48h", // "latest" | "24h" | "48h" | "72h" | "all" | "single:<idx>"
    region: "all", status: "all", plat: "all", fmt: "all",
    hideRisk: true, q: "", sort: "score", selectedId: null
  };

  const $ = id => document.getElementById(id);
  const esc = s => String(s || "").replace(/[&<>"']/g, m => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[m]));
  const toast = msg => {
    const el = $("toast"); el.textContent = msg; el.classList.add("show");
    clearTimeout(toast._t); toast._t = setTimeout(() => el.classList.remove("show"), 2000);
  };
  const IN_IFRAME = (() => { try { return window.self !== window.top; } catch { return true; } })();
  const copyText = async (txt, msg = "已复制") => {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(txt);
        toast(msg);
        return true;
      }
    } catch {}
    try {
      const ta = document.createElement("textarea");
      ta.value = txt; ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.focus(); ta.select();
      const ok = document.execCommand("copy");
      ta.remove();
      if (ok) { toast(msg); return true; }
    } catch {}
    return false;
  };
  const showUrlFallback = (url) => {
    document.querySelectorAll(".url-fallback").forEach(el => el.remove());
    const box = document.createElement("div");
    box.className = "url-fallback";
    box.innerHTML = `<span>原链（按 ⌘C 复制）：</span><input type="text" readonly value="${esc(url)}"><button class="btn" style="padding:3px 8px">关闭</button>`;
    const target = $("inlineDetailPane")?.children.length ? $("inlineDetailPane") : $("detailPane");
    if (target) target.prepend(box);
    const inp = box.querySelector("input");
    inp.focus(); inp.select();
    box.querySelector("button").onclick = () => box.remove();
  };
  const handleExternalClick = async (e, url) => {
    if (!IN_IFRAME) return;
    e.preventDefault();
    const ok = await copyText(url, "内置预览禁用了外链弹窗，已自动复制链接（粘贴到浏览器打开）");
    showUrlFallback(url);
    if (!ok) toast("内置预览禁用了弹窗，请按 ⌘C 复制上方链接到浏览器打开");
  };
  const getMark = tid => states[tid] || "todo";
  const setMark = (tid, val) => {
    if (val === "todo") delete states[tid]; else states[tid] = val;
    try { localStorage.setItem(STORE_KEY, JSON.stringify(states)); } catch {}
    render();
  };

  function runTimestamp(r) {
    if (r.ts_iso) {
      const ms = Date.parse(r.ts_iso);
      if (!Number.isNaN(ms)) return ms;
    }
    const ms = Date.parse(`${r.date}T${r.time || "00:00"}:00+08:00`);
    return Number.isNaN(ms) ? 0 : ms;
  }

  function mergeRuns(runs, label) {
    if (!runs.length) return null;
    if (runs.length === 1) {
      const r = runs[0];
      const rTs = runTimestamp(r);
      const shortLbl = `${(r.date || "").slice(5)} ${r.time || ""}`.trim();
      return {
        label: label || r.label,
        isMerged: false,
        runCount: 1,
        total_items: r.total_items,
        topics: r.topics.map(t => ({
          ...t,
          seen_count: 1,
          first_seen_label: shortLbl,
          last_seen_label: shortLbl,
          last_seen_ts: rTs,
          in_latest: true,
        })),
      };
    }

    const latestRunId = runs[0].id;
    const byKey = new Map();
    const urlToKey = new Map();
    const normTitle = s => String(s || "").toLowerCase().replace(/[^\w\u4e00-\u9fff]/g, "");

    const mergeInto = (acc, t, r, rTs, shortLbl) => {
      acc._runIds.add(r.id);
      acc.seen_count = acc._runIds.size;
      if (rTs >= acc.last_seen_ts) { acc.last_seen_ts = rTs; acc.last_seen_label = shortLbl; }
      if (rTs <= acc._first_ts) { acc._first_ts = rTs; acc.first_seen_label = shortLbl; }
      if (r.id === latestRunId) acc.in_latest = true;

      // 合并平台集合
      const pSet = new Set([...(acc.platforms || []), ...(t.platforms || [])]);
      acc.platforms = Array.from(pSet);
      if (acc.region !== t.region && t.region) {
        if ((acc.region === "cn" && t.region === "global") || (acc.region === "global" && t.region === "cn") || t.region === "both") {
          acc.region = "both";
        }
      }

      // 合并来源链接（按 URL 去重，保留最高排名）
      const itemMap = new Map((acc.items || []).map(it => [it.url || it.title, it]));
      (t.items || []).forEach(it => {
        const ik = it.url || it.title;
        const old = itemMap.get(ik);
        if (!old || (it.rank || 999) < (old.rank || 999)) itemMap.set(ik, it);
      });
      acc.items = Array.from(itemMap.values());

      // 分数取窗口内最高分；优先保留含 AI 评估和含演示图深读的版本
      const tHasDeepImg = (t.deep?.media_images || []).length > 0;
      const aHasDeepImg = (acc.deep?.media_images || []).length > 0;
      if ((!acc.deep && t.deep) || (!aHasDeepImg && tHasDeepImg)) {
        acc.deep = t.deep;
      }
      const betterScore = (t.score || 0) > (acc.score || 0);
      const upgradeLlm = !acc.llm && t.llm;
      if (betterScore || upgradeLlm) {
        if (betterScore) {
          acc.score = t.score;
          acc.score_parts = t.score_parts;
          acc.rule = t.rule;
          acc.heat_summary = t.heat_summary;
        }
        if (t.llm && (upgradeLlm || betterScore)) acc.llm = t.llm;
      }
      // 保留中文标题（若当前为原文而另一轮已翻译）
      if (t.title && t.title !== t.title_orig && acc.title === acc.title_orig) {
        acc.title = t.title;
      }
      if (!acc.context_zh && t.context_zh) acc.context_zh = t.context_zh;
    };

    runs.forEach(r => {
      const rTs = runTimestamp(r);
      const shortLbl = `${(r.date || "").slice(5)} ${r.time || ""}`.trim();
      (r.topics || []).forEach(t => {
        const uKey = t.primary_url && !/search(\.bilibili|\/|\?q=)/i.test(t.primary_url) ? t.primary_url : "";
        let key = t.topic_id || normTitle(t.title_orig || t.title);
        if (uKey && urlToKey.has(uKey)) key = urlToKey.get(uKey);
        if (!byKey.has(key)) {
          const clone = {
            ...t,
            platforms: [...(t.platforms || [])],
            items: [...(t.items || [])],
            _runIds: new Set([r.id]),
            seen_count: 1,
            _first_ts: rTs,
            last_seen_ts: rTs,
            first_seen_label: shortLbl,
            last_seen_label: shortLbl,
            in_latest: r.id === latestRunId,
          };
          byKey.set(key, clone);
          if (uKey) urlToKey.set(uKey, key);
        } else {
          mergeInto(byKey.get(key), t, r, rTs, shortLbl);
        }
      });
    });

    const topics = Array.from(byKey.values());
    const totalRaw = runs.reduce((s, r) => s + (r.total_items || 0), 0);
    return {
      label,
      isMerged: true,
      runCount: runs.length,
      total_items: totalRaw,
      topics,
    };
  }

  let _viewCacheKey = "";
  let _viewCacheVal = null;
  function currentView() {
    if (!DATA.runs.length) return null;
    if (_viewCacheKey === st.mode && _viewCacheVal) return _viewCacheVal;
    let res = null;
    if (st.mode.startsWith("single:")) {
      const idx = Math.max(0, Math.min(DATA.runs.length - 1, Number(st.mode.slice(7)) || 0));
      res = mergeRuns([DATA.runs[idx]], DATA.runs[idx].label);
    } else if (st.mode === "latest") {
      res = mergeRuns([DATA.runs[0]], DATA.runs[0].label);
    } else if (st.mode === "all") {
      res = mergeRuns(DATA.runs, `全部历史（合并 ${DATA.runs.length} 轮）`);
    } else {
      const hours = st.mode === "24h" ? 24 : (st.mode === "72h" ? 72 : 48);
      const latestTs = runTimestamp(DATA.runs[0]);
      const picked = DATA.runs.filter((r, i) => i === 0 || (latestTs - runTimestamp(r)) <= hours * 3600 * 1000);
      const name = hours === 24 ? "最近 24 小时" : (hours === 72 ? "最近 3 天" : "最近 2 天");
      res = mergeRuns(picked, `${name}（合并 ${picked.length} 轮）`);
    }
    _viewCacheKey = st.mode;
    _viewCacheVal = res;
    return res;
  }

  function renderPlatChips() {
    const view = currentView();
    const box = $("platChips");
    if (!view) { box.innerHTML = ""; return; }
    const present = new Set();
    view.topics.forEach(t => (t.platforms || []).forEach(p => present.add(p)));
    const chips = [{ v: "all", label: "全部平台" }];
    P_ORDER.forEach(p => { if (present.has(p)) chips.push({ v: p, label: P_CN[p] || p }); });
    chips.push({ v: "cross", label: "🔥 跨平台" });
    if (!chips.some(c => c.v === st.plat)) st.plat = "all";
    box.innerHTML = chips.map(c => `<button class="chip ${st.plat === c.v ? "active" : ""}" data-v="${c.v}">${c.label}</button>`).join("");
  }

  function filteredTopics() {
    const view = currentView();
    if (!view) return [];
    const q = st.q.trim().toLowerCase();
    const list = view.topics.filter(t => {
      const reg = t.region || "cn";
      if (st.region === "cn" && reg === "global") return false;
      if (st.region === "global" && reg === "cn") return false;
      const mark = getMark(t.topic_id);
      if (st.status !== "all" && mark !== st.status) return false;
      if (st.plat === "cross" && t.platforms.length < 2) return false;
      if (st.plat !== "all" && st.plat !== "cross" && !t.platforms.includes(st.plat)) return false;
      const L = t.llm || null;
      if (st.fmt === "llm" && !L) return false;
      if (st.fmt === "3-5" && !(L && (L.format || "").includes("3-5"))) return false;
      if (st.fmt === "60" && !(L && (L.format || "").includes("60"))) return false;
      if (st.hideRisk && L && (L.risk === "高" || (L.format || "").includes("不建议"))) return false;
      if (q) {
        const hay = [t.title, t.title_orig, t.context_zh, t.deep?.one_liner, L?.summary, L?.angle, L?.title_idea, ...(t.rule?.track_hits || [])].join(" ").toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
    const vid = t => typeof t.score_parts?.["视频适配"] === "number" ? t.score_parts["视频适配"] : -1;
    list.sort((a, b) => {
      if (st.sort === "seen") return (b.seen_count || 1) - (a.seen_count || 1) || b.score - a.score;
      if (st.sort === "recent") return (b.last_seen_ts || 0) - (a.last_seen_ts || 0) || b.score - a.score;
      if (st.sort === "video") return vid(b) - vid(a) || b.score - a.score;
      if (st.sort === "heat") return (b.rule?.heat || 0) - (a.rule?.heat || 0) || b.score - a.score;
      if (st.sort === "cross") return b.platforms.length - a.platforms.length || b.score - a.score;
      return b.score - a.score || (b.seen_count || 1) - (a.seen_count || 1);
    });
    return list;
  }

  function scoreClass(t) {
    if (t.llm?.risk === "高") return "s-risk";
    if (t.score >= 65) return "s-high";
    if (t.score >= 55) return "s-mid";
    return "s-low";
  }

  function renderTop() {
    $("winSeg").querySelectorAll("button").forEach(b => b.classList.toggle("active", b.dataset.v === st.mode));
    const sel = $("runSelect");
    if (!sel.options.length && DATA.runs.length) {
      const og1 = document.createElement("optgroup");
      og1.label = "合并窗口（跨时段自动去重）";
      [
        ["48h", "合并：最近 2 天（48h）"],
        ["24h", "合并：最近 24 小时"],
        ["72h", "合并：最近 3 天（72h）"],
        ["all", `合并：全部历史（共 ${DATA.runs.length} 轮）`],
      ].forEach(([v, lbl]) => {
        const o = document.createElement("option"); o.value = v; o.textContent = lbl; og1.appendChild(o);
      });
      const og2 = document.createElement("optgroup");
      og2.label = "单次抓取快照";
      DATA.runs.forEach((r, i) => {
        const opt = document.createElement("option");
        opt.value = `single:${i}`; opt.textContent = `${r.label}（${r.topics.length}话题）`;
        og2.appendChild(opt);
      });
      sel.appendChild(og1);
      sel.appendChild(og2);
    }
    sel.value = st.mode === "latest" ? "single:0" : st.mode;

    const view = currentView();
    if (!view) { $("kpis").innerHTML = '<span class="kpi">暂无数据</span>'; return; }
    const starred = view.topics.filter(t => getMark(t.topic_id) === "star").length;
    const llmCount = view.topics.filter(t => t.llm).length;
    const globalCount = view.topics.filter(t => t.region === "global" || t.region === "both").length;
    $("kpis").innerHTML = [
      view.isMerged ? `<span class="kpi">合并<b>${view.runCount}轮</b></span>` : `<span class="kpi">抓取<b>${view.total_items}</b></span>`,
      `<span class="kpi">去重话题<b>${view.topics.length}</b></span>`,
      `<span class="kpi">🌍全球<b>${globalCount}</b></span>`,
      `<span class="kpi">AI已评<b>${llmCount}</b></span>`,
      `<span class="kpi">⭐想做<b>${starred}</b></span>`,
    ].join("");
  }

  function renderList(list) {
    const view = currentView();
    $("listCount").textContent = `${view?.label || ""} · 显示 ${list.length} 条（去重后共 ${view?.topics.length || 0} 条）`;
    const body = $("listBody");
    if (!list.length) {
      body.innerHTML = '<div class="empty-state">当前筛选条件下没有话题，试试清空搜索或切换筛选项。</div>';
      return;
    }
    if (!list.some(t => t.topic_id === st.selectedId)) st.selectedId = list[0].topic_id;
    const isMerged = Boolean(view?.isMerged);
    body.innerHTML = list.map(t => {
      const mark = getMark(t.topic_id);
      const L = t.llm;
      const plats = t.platforms.map(p => `<span class="pill p-${p}">${P_CN[p] || p}</span>`).join(" ");
      const regPill = t.region === "global" ? `<span class="pill p-global">🌍 全球</span>` : "";
      const deepPill = t.deep ? `<span class="pill p-deep">${(t.deep.media_images || []).length ? "🖼 速读+图" : "📖 速读"}</span>` : "";
      const seenPill = isMerged && (t.seen_count || 1) >= 2
        ? `<span class="pill p-seen">持续 ${t.seen_count} 轮</span>`
        : (isMerged && !t.in_latest ? `<span class="pill p-time">🕒 ${esc(t.last_seen_label)}</span>` : "");
      const cross = t.platforms.length >= 2 ? `<span class="pill p-cross">跨${t.platforms.length}平台</span>` : "";
      const hits = (t.rule?.track_hits || []).slice(0, 3).map(w => `<span class="pill p-kw">${esc(w)}</span>`).join("");
      const fmtHtml = L
        ? `<span class="pill p-fmt">${esc(L.format)}</span>` + (L.risk && L.risk !== "低" ? `<span class="pill p-risk-${esc(L.risk)}">${esc(L.risk)}风险</span>` : "")
        : `<span class="pill p-rule">仅规则分</span>`;
      const showOrig = t.title_orig && t.title_orig !== t.title;
      const angle = t.deep?.one_liner || L?.angle || t.context_zh || t.items?.[0]?.excerpt || "未进入 AI 评估候选，可点右侧查看原链";
      const isSel = t.topic_id === st.selectedId;
      return `<div class="row-wrap">
      <div class="row ${isSel ? "selected" : ""} ${mark === "skip" ? "is-skipped" : ""}" data-id="${esc(t.topic_id)}">
        <div class="acts">
          <button class="icon-btn star ${mark === "star" ? "on" : ""}" data-act="star" title="标记想做 (S)">★</button>
          <button class="icon-btn skip ${mark === "skip" ? "on" : ""}" data-act="skip" title="跳过 (X)">✕</button>
        </div>
        <div class="score-badge ${scoreClass(t)}">${t.score}</div>
        <div>
          <div class="topic-title">${esc(t.title)}</div>
          ${showOrig ? `<div class="topic-orig">${esc(t.title_orig)}</div>` : ""}
          <div class="topic-angle">${esc(angle)}</div>
          <div class="topic-tags"><span class="mobile-meta">${plats}${fmtHtml}</span>${deepPill}${seenPill}${regPill}${cross}${hits}</div>
        </div>
        <div class="col-plat">
          <div>${plats}</div>
          <div class="heat" title="${esc(t.heat_summary)}">${esc(t.heat_summary)}</div>
        </div>
        <div class="col-fmt">${fmtHtml}</div>
        <a class="ext-link" href="${esc(t.primary_url)}" target="_blank" rel="noopener" title="打开原链接 (O)" data-ext="1" data-url="${esc(t.primary_url)}">↗</a>
      </div>
      ${isSel ? `<div class="inline-detail" id="inlineDetailPane"></div>` : ""}
      </div>`;
    }).join("");
  }

  function buildDetailHtml(t) {
    const mark = getMark(t.topic_id);
    const L = t.llm;
    const sp = t.score_parts || {};
    const showOrig = t.title_orig && t.title_orig !== t.title;
    const riskHtml = L && L.risk && L.risk !== "低"
      ? `<div class="risk-banner ${esc(L.risk)}">⚠️ <b>${esc(L.risk)}风险</b>：${esc(L.risk_reason || "注意核实与合规")}</div>` : "";
    const bar = (label, val, max, cls = "") => {
      const n = typeof val === "number" ? val : 0;
      const pct = Math.max(0, Math.min(100, Math.abs(n) / max * 100));
      return `<div class="bar-row"><span>${label}</span><div class="bar-track"><div class="bar-fill ${cls}" style="width:${pct}%"></div></div><span style="text-align:right;font-variant-numeric:tabular-nums">${typeof val === "number" ? val : "—"}/${max}</span></div>`;
    };
    const subHtml = L ? `<div class="sub-grid">
      <div class="sub-item"><b>${L.visual}</b>画面/10</div>
      <div class="sub-item"><b>${L.insight}</b>解读/10</div>
      <div class="sub-item"><b>${L.audience}</b>传播/10</div>
      <div class="sub-item"><b>${L.fit}</b>契合/10</div>
      <div class="sub-item"><b>${L.timeliness}</b>时效/5</div>
    </div>` : "";
    const srcs = (t.items || []).map(it => `<div class="src-item">
      <div class="src-top">
        <span class="pill p-${esc(it.platform)}">${P_CN[it.platform] || it.platform}</span>
        <span>${esc(it.kind)} #${it.rank}</span>
        <span>${esc(it.heat_text)}</span>
        ${it.meta?.tname ? `<span>分区：${esc(it.meta.tname)}</span>` : ""}
        <span style="margin-left:auto;display:inline-flex;gap:8px;align-items:center">
          <button class="copy-btn" data-copy-url="${esc(it.url)}">复制链接</button>
          <a href="${esc(it.url)}" target="_blank" rel="noopener" data-ext="1" data-url="${esc(it.url)}">打开 ↗</a>
        </span>
      </div>
      <div class="src-title">${esc(it.title)}</div>
      ${it.excerpt ? `<div class="src-excerpt">${esc(it.excerpt)}</div>` : ""}
    </div>`).join("");
    const D = t.deep;
    const cleanQZh = (t.title || "").split(/[：:（(？?]/)[0].trim().slice(0, 24);
    const cleanQEn = (t.title_orig || t.title || "").replace(/^[^/]+\//, "").trim().slice(0, 36);
    const researchLinks = [
      { label: "搜 B站看别人怎么拍", url: "https://search.bilibili.com/all?keyword=" + encodeURIComponent(cleanQZh) },
      { label: "搜抖音热度", url: "https://www.douyin.com/search/" + encodeURIComponent(cleanQZh) },
      { label: "搜 YouTube 演示", url: "https://www.youtube.com/results?search_query=" + encodeURIComponent(t.region === "global" ? cleanQEn : cleanQZh) },
      { label: "搜 X 一手讨论", url: "https://x.com/search?q=" + encodeURIComponent(t.region === "global" ? cleanQEn : cleanQZh) },
    ];
    const deepHtml = D ? `<div class="deep-card">
      <div class="deep-head"><span>📖 中文深度速读（已抓原内容提炼）</span>${(D.media_images || []).length ? `<span>${D.media_images.length} 张演示图</span>` : ""}</div>
      ${D.one_liner ? `<div class="deep-one">${esc(D.one_liner)}</div>` : ""}
      ${(D.media_images || []).length ? `<div class="media-grid">${D.media_images.map(im => `<a class="media-thumb" href="${esc(im.url)}" target="_blank" rel="noopener" data-ext="1" data-url="${esc(im.url)}"><img src="${esc(im.url)}" alt="${esc(im.alt || "演示图")}" referrerpolicy="no-referrer" loading="lazy" onerror="this.closest('.media-thumb').style.display='none'">${im.alt ? `<span title="${esc(im.alt)}">${esc(im.alt)}</span>` : ""}</a>`).join("")}</div>` : ""}
      ${(D.extra_links || []).length ? `<div class="quick-links" style="margin-bottom:8px">${D.extra_links.map(lk => `<a class="qlink" href="${esc(lk.url)}" target="_blank" rel="noopener" data-ext="1" data-url="${esc(lk.url)}">🔗 ${esc(lk.label)} ↗</a>`).join("")}</div>` : ""}
      ${(D.key_points || []).length ? `<div class="deep-sub"><span>核心干货要点</span></div><ul class="deep-ul">${D.key_points.map(p => `<li>${esc(p)}</li>`).join("")}</ul>` : ""}
      ${(D.debates || []).length ? `<div class="deep-sub"><span>评论区 / 行业观点</span></div><ul class="deep-ul">${D.debates.map(p => `<li>${esc(p)}</li>`).join("")}</ul>` : ""}
      ${D.hook_3s ? `<div class="deep-sub"><span>开头 3 秒口播钩子</span><button class="copy-btn" data-copy="hook">复制</button></div><div class="hook-box">${esc(D.hook_3s)}</div>` : ""}
      ${(D.visual_ideas || []).length ? `<div class="deep-sub"><span>拍视频画面与素材建议</span></div><ul class="deep-ul">${D.visual_ideas.map(p => `<li>${esc(p)}</li>`).join("")}</ul>` : ""}
    </div>` : "";
    const researchHtml = `<div class="d-box">
      <div class="d-label"><span>🎬 跨站找参考视频与素材</span></div>
      <div class="quick-links">${researchLinks.map(lk => `<a class="qlink" href="${esc(lk.url)}" target="_blank" rel="noopener" data-ext="1" data-url="${esc(lk.url)}">${esc(lk.label)} ↗</a>`).join("")}</div>
    </div>`;
    const traceHtml = (t.seen_count || 1) >= 2
      ? `<div class="d-trace">📅 窗口内在榜 ${t.seen_count} 轮（${esc(t.first_seen_label)} → ${esc(t.last_seen_label)}）</div>`
      : (currentView()?.isMerged ? `<div class="d-trace">🕒 上榜时间：${esc(t.last_seen_label)}</div>` : "");
    return `
      <div class="d-head">
        <div>
          <h2 class="d-title">${esc(t.title)}</h2>
          ${showOrig ? `<div class="d-orig">原文：${esc(t.title_orig)}</div>` : ""}
          ${traceHtml}
        </div>
        <div class="score-badge ${scoreClass(t)}" style="min-width:56px;padding:6px 8px;font-size:15px">${t.score}</div>
      </div>
      <div class="d-status-bar">
        <button class="btn ${mark === "todo" ? "btn-primary" : ""}" data-dmark="todo">待看</button>
        <button class="btn ${mark === "star" ? "btn-primary" : ""}" data-dmark="star">⭐ 想做</button>
        <button class="btn ${mark === "skip" ? "btn-primary" : ""}" data-dmark="skip">✕ 跳过</button>
        <button class="btn" data-copy-md="1" style="margin-left:auto">复制选题 Markdown</button>
        <button class="btn" data-copy-url="${esc(t.primary_url)}">复制链接</button>
        <a class="btn" href="${esc(t.primary_url)}" target="_blank" rel="noopener" data-ext="1" data-url="${esc(t.primary_url)}">打开原链 ↗</a>
      </div>
      ${riskHtml}
      ${deepHtml}
      ${researchHtml}
      ${t.context_zh ? `<div class="d-box"><div class="d-label"><span>背景解释</span></div><div>${esc(t.context_zh)}</div></div>` : ""}
      ${L ? `
        <div class="d-box"><div class="d-label"><span>是什么</span><span>${esc(L.format)}</span></div><div>${esc(L.summary)}</div></div>
        <div class="d-box"><div class="d-label"><span>切入角度</span><button class="copy-btn" data-copy="angle">复制</button></div><div>${esc(L.angle)}</div></div>
        <div class="d-box"><div class="d-label"><span>候选标题</span><button class="copy-btn" data-copy="title">复制</button></div><div style="font-weight:600">${esc(L.title_idea)}</div></div>
        <div class="d-box"><div class="d-label"><span>AI 打分理由</span></div><div>${esc(L.reason)}</div></div>
      ` : `<div class="d-box"><div class="d-label"><span>说明</span></div><div>该话题未进入本轮 AI 深度评估候选，可点原链核实后手动标「想做」。</div></div>`}
      <div class="d-box">
        <div class="d-label"><span>得分拆解</span><span>${(t.rule?.track_hits || []).length ? "赛道词：" + esc(t.rule.track_hits.join("、")) : ""}</span></div>
        <div class="bars">
          ${bar("热度", sp["热度"], 25)}
          ${bar("跨平台", sp["跨平台"], 15)}
          ${bar("赛道匹配", sp["赛道"], 15)}
          ${bar("视频适配", sp["视频适配"], 45, "good")}
          ${sp["风险扣分"] ? bar("风险扣分", sp["风险扣分"], 25, "warn") : ""}
        </div>
        ${subHtml}
      </div>
      <div style="margin-top:12px">
        <div class="d-label" style="margin-bottom:8px"><span>来源条目（${(t.items || []).length}）</span></div>
        ${srcs}
      </div>
    `;
  }

  function bindDetailEvents(container, t) {
    if (!container) return;
    const L = t.llm || {};
    container.querySelectorAll("[data-dmark]").forEach(b => b.onclick = () => setMark(t.topic_id, b.dataset.dmark));
    container.querySelectorAll("[data-copy]").forEach(b => b.onclick = () => {
      if (b.dataset.copy === "angle") copyText(L.angle, "已复制切入角度");
      if (b.dataset.copy === "title") copyText(L.title_idea, "已复制候选标题");
      if (b.dataset.copy === "hook") copyText(t.deep?.hook_3s || "", "已复制 3 秒口播钩子");
    });
    container.querySelectorAll("[data-copy-url]").forEach(b => b.onclick = async () => {
      const u = b.dataset.copyUrl;
      const ok = await copyText(u, "已复制原链接");
      if (!ok) showUrlFallback(u);
    });
    container.querySelectorAll("[data-ext]").forEach(a => a.onclick = e => handleExternalClick(e, a.dataset.url || a.href));
    const mdBtn = container.querySelector("[data-copy-md]");
    if (mdBtn) mdBtn.onclick = () => copyText(topicToMd(t), "已复制 Markdown，可直接粘进 Obsidian");
  }

  function renderDetail(list) {
    const pane = $("detailPane");
    const inlinePane = $("inlineDetailPane");
    const t = list.find(x => x.topic_id === st.selectedId);
    if (!t) {
      pane.innerHTML = '<div class="detail-empty">点击左侧任意话题查看详情与得分拆解</div>';
      if (inlinePane) inlinePane.innerHTML = "";
      return;
    }
    const html = buildDetailHtml(t);
    pane.innerHTML = html;
    bindDetailEvents(pane, t);
    if (inlinePane) {
      inlinePane.innerHTML = html;
      bindDetailEvents(inlinePane, t);
    }
  }

  function topicToMd(t) {
    const L = t.llm || {};
    const lines = [
      `## ${t.title}（${t.score}分）`,
      t.title_orig && t.title_orig !== t.title ? `- **原文**：${t.title_orig}` : "",
      t.context_zh ? `- **背景**：${t.context_zh}` : "",
      L.summary ? `- **是什么**：${L.summary}` : "",
      L.format ? `- **形式**：${L.format}｜风险：${L.risk || "未评估"}` : "",
      L.angle ? `- **切入角度**：${L.angle}` : "",
      L.title_idea ? `- **候选标题**：${L.title_idea}` : "",
      `- **原链接**：${t.primary_url}`,
    ].filter(Boolean);
    return lines.join("\n");
  }

  function render() {
    renderTop();
    renderPlatChips();
    const list = filteredTopics();
    renderList(list);
    renderDetail(list);
  }

  $("winSeg").onclick = e => {
    const b = e.target.closest("button"); if (!b) return;
    st.mode = b.dataset.v; st.selectedId = null; render();
  };
  $("runSelect").onchange = e => { st.mode = e.target.value; st.selectedId = null; render(); };
  $("regionSeg").onclick = e => {
    const b = e.target.closest("button"); if (!b) return;
    st.region = b.dataset.v;
    $("regionSeg").querySelectorAll("button").forEach(x => x.classList.toggle("active", x === b));
    render();
  };
  $("statusSeg").onclick = e => {
    const b = e.target.closest("button"); if (!b) return;
    st.status = b.dataset.v;
    $("statusSeg").querySelectorAll("button").forEach(x => x.classList.toggle("active", x === b));
    render();
  };
  $("platChips").onclick = e => {
    const b = e.target.closest("button"); if (!b) return;
    st.plat = b.dataset.v;
    render();
  };
  $("fmtSelect").onchange = e => { st.fmt = e.target.value; render(); };
  $("hideRisk").onchange = e => { st.hideRisk = e.target.checked; render(); };
  $("searchInput").oninput = e => { st.q = e.target.value; render(); };
  $("sortSelect").onchange = e => { st.sort = e.target.value; render(); };

  $("listBody").onclick = e => {
    const ext = e.target.closest("[data-ext]");
    if (ext) { handleExternalClick(e, ext.dataset.url || ext.href); return; }
    if (e.target.closest(".inline-detail")) return;
    const row = e.target.closest(".row"); if (!row) return;
    const tid = row.dataset.id;
    const act = e.target.closest("[data-act]")?.dataset.act;
    if (act) {
      e.stopPropagation();
      const cur = getMark(tid);
      setMark(tid, cur === act ? "todo" : act);
      return;
    }
    st.selectedId = tid;
    render();
  };

  $("exportStarred").onclick = () => {
    const allView = mergeRuns(DATA.runs, "全部历史");
    if (!allView) return;
    const starred = allView.topics.filter(t => getMark(t.topic_id) === "star");
    if (!starred.length) { toast("还没有标记「⭐ 想做」的话题"); return; }
    const md = `# 想做选题清单（${currentView()?.label || "汇总"}）\n\n` + starred.map(topicToMd).join("\n\n");
    copyText(md, `已复制 ${starred.length} 条想做选题的 Markdown`);
  };

  document.addEventListener("keydown", e => {
    if (["INPUT","TEXTAREA","SELECT"].includes(document.activeElement?.tagName)) return;
    const list = filteredTopics(); if (!list.length) return;
    const idx = Math.max(0, list.findIndex(t => t.topic_id === st.selectedId));
    if (e.key === "ArrowDown" || e.key === "j") {
      e.preventDefault(); st.selectedId = list[Math.min(list.length - 1, idx + 1)].topic_id; render();
      document.querySelector(".row.selected")?.scrollIntoView({ block: "nearest" });
    } else if (e.key === "ArrowUp" || e.key === "k") {
      e.preventDefault(); st.selectedId = list[Math.max(0, idx - 1)].topic_id; render();
      document.querySelector(".row.selected")?.scrollIntoView({ block: "nearest" });
    } else if (e.key.toLowerCase() === "s") {
      const tid = list[idx].topic_id; setMark(tid, getMark(tid) === "star" ? "todo" : "star");
    } else if (e.key.toLowerCase() === "x") {
      const tid = list[idx].topic_id; setMark(tid, getMark(tid) === "skip" ? "todo" : "skip");
    } else if (e.key.toLowerCase() === "o") {
      const u = list[idx].primary_url;
      if (IN_IFRAME) { handleExternalClick(e, u); } else { window.open(u, "_blank", "noopener"); }
    }
  });

  render();
})();
</script>
</body>
</html>
"""


def build_dashboard(data_dir: Path, output_html: Path, max_runs: int = 16) -> dict:
    """扫描 data/YYYY-MM-DD/topics_*.json，生成 dashboard_data.js 与内联单文件 看板.html。"""
    topic_files = sorted(data_dir.glob("*/topics_*.json"), reverse=True)[:max_runs]
    runs = []
    keep_meta = ("tname", "up", "hn_url", "hn_id")
    for tf in topic_files:
        day = tf.parent.name
        stamp = tf.stem.replace("topics_", "")
        hhmm = f"{stamp[:2]}:{stamp[2:4]}" if len(stamp) == 4 else stamp
        hour = int(stamp[:2]) if len(stamp) >= 2 and stamp[:2].isdigit() else 12
        slot = "早报" if hour < 12 else "晚报"
        topics = json.loads(tf.read_text("utf-8"))
        sf = tf.parent / f"summary_{stamp}.json"
        total_items = sum(len(t.get("items") or []) for t in topics)
        llm_status = ""
        if sf.exists():
            try:
                s = json.loads(sf.read_text("utf-8"))
                total_items = (s.get("stats") or {}).get("total", total_items)
                llm_status = s.get("llm_status", "")
            except Exception:  # noqa: BLE001
                pass
        compact_topics = []
        for t in topics:
            p = primary_item(t)
            slim_items = []
            for it in (t.get("items") or [])[:5]:
                m = it.get("meta") or {}
                slim_items.append({
                    "platform": it.get("platform"),
                    "kind": it.get("kind"),
                    "rank": it.get("rank"),
                    "title": it.get("title"),
                    "url": it.get("url"),
                    "heat_text": it.get("heat_text"),
                    "excerpt": (it.get("excerpt") or "")[:180],
                    "meta": {k: m[k] for k in keep_meta if m.get(k)},
                })
            compact_topics.append({
                "topic_id": stable_topic_id(t),
                "region": infer_region(t),
                "title": t.get("title", ""),
                "title_orig": t.get("title_orig") or t.get("title", ""),
                "context_zh": t.get("context_zh") or "",
                "platforms": t.get("platforms") or [],
                "score": t.get("score", 0),
                "pre_score": t.get("pre_score", 0),
                "score_parts": t.get("score_parts") or {},
                "rule": t.get("rule") or {},
                "llm": t.get("llm"),
                "deep": t.get("deep"),
                "primary_url": p.get("url", ""),
                "heat_summary": heat_summary(t),
                "items": slim_items,
            })
        runs.append({
            "id": f"{day}_{stamp}",
            "date": day,
            "time": hhmm,
            "ts_iso": f"{day}T{hhmm}:00+08:00" if len(hhmm) == 5 else f"{day}T00:00:00+08:00",
            "slot": slot,
            "label": f"{day} {slot} {hhmm}",
            "total_items": total_items,
            "llm_status": llm_status,
            "topics": compact_topics,
        })

    data_js = data_dir / "dashboard_data.js"
    payload = {"generated_at": datetime.now().isoformat(timespec="seconds"), "runs": runs}
    raw_json = json.dumps(payload, ensure_ascii=False)
    data_js.write_text("window.__HOT_MONITOR_DATA__ = " + raw_json + ";\n", "utf-8")

    safe_inline = raw_json.replace("</", "<\\/")
    output_html.write_text(HTML_TEMPLATE.replace("__INLINE_DATA__", safe_inline), "utf-8")
    return {"html_file": str(output_html), "data_js": str(data_js), "runs": len(runs)}
