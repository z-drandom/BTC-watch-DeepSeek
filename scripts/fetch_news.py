#!/usr/bin/env python3
"""
BTC-watch-Google 每日自动新闻抓取与双路（大模型 + 规则引擎）评分脚本
支持：
1. 官方机构 RSS (Fed, SEC, BLS)
2. 加密财经媒体 & ETF 资金流 & 聚合 (The Block, Cointelegraph, Reuters, Farside)
3. 中国官媒 & 沙特官媒 (Xinhua, China Daily, SPA, Arab News)
4. 双路分析：优先调用 Gemini / DeepSeek API，冲突以大模型为主；掉线自动降级规则引擎
"""

import email.utils
import html
import json
import os
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
NEWS_JSON = ROOT / "news.json"
SOURCE_STATS_JSON = ROOT / "source_stats.json"

UA = "BTCWatchGoogleBot/1.0 (+https://github.com/z-drandom/BTC-watch-Google)"
MAX_EVENTS = 60
LOOKBACK_HOURS = 48

FEEDS = [
    # 一级官方机构
    {"name": "美联储", "tier": "official", "rel": 100, "url": "https://www.federalreserve.gov/feeds/press_all.xml", "filter": False},
    {"name": "美国SEC", "tier": "official", "rel": 100, "url": "https://www.sec.gov/news/pressreleases.rss", "filter": True},
    {"name": "美国劳工统计局", "tier": "official", "rel": 100, "url": "https://www.bls.gov/feed/bls_latest.rss", "filter": True},
    # 加密财经媒体 & 聚合
    {"name": "The Block", "tier": "crypto", "rel": 72, "url": "https://www.theblock.co/rss.xml", "filter": True},
    {"name": "Cointelegraph", "tier": "crypto", "rel": 72, "url": "https://cointelegraph.com/rss", "filter": True},
    {"name": "路透社", "tier": "finance", "rel": 90, "url": "https://news.google.com/rss/search?q=site:reuters.com+(bitcoin+OR+crypto+OR+%22federal+reserve%22+OR+inflation+OR+treasury)&hl=en-US&gl=US&ceid=US:en", "filter": False},
    # 中国官媒 & 沙特官媒（共同参与评分）
    {"name": "新华社", "tier": "state_cn", "rel": 85, "url": "http://www.xinhuanet.com/english/rss/businessrss.xml", "filter": True},
    {"name": "中国官媒聚合", "tier": "state_cn", "rel": 85, "url": "https://news.google.com/rss/search?q=(site:news.cn+OR+site:xinhuanet.com+OR+site:chinadaily.com.cn)+(economy+OR+PBOC+OR+Fed+OR+dollar+OR+bitcoin+OR+tariff)&hl=en-US&gl=US&ceid=US:en", "filter": False},
    {"name": "沙特官媒聚合", "tier": "state_sa", "rel": 85, "url": "https://news.google.com/rss/search?q=(site:spa.gov.sa+OR+site:arabnews.com)+(oil+OR+OPEC+OR+Fed+OR+dollar+OR+crypto+OR+bitcoin+OR+economy)&hl=en-US&gl=US&ceid=US:en", "filter": False},
]

RELEVANCE_RE = re.compile(
    r"\b(bitcoin|btc|crypto|cryptocurrency|etf|sec|fed|fomc|rate|rates|inflation|cpi|ppi|payroll|jobs|unemployment|"
    r"treasury|yield|dollar|dxy|oil|opec|pboc|tariff|sanction|war|ceasefire|liquidity|binance|coinbase|stablecoin|quantum)\b",
    re.I,
)

BULL_KW = [
    ("etf inflow", 18), ("net inflow", 18), ("rate cut", 22), ("cut rates", 22), ("cuts rates", 22),
    ("dovish", 16), ("easing", 14), ("stimulus", 15), ("approves", 16), ("approved", 16),
    ("adoption", 12), ("buys", 12), ("bought", 12), ("accumulat", 12), ("ceasefire", 14),
    ("inflation cools", 16), ("lower than expected", 12), ("rebound", 10), ("rally", 10), ("surge", 10),
]

BEAR_KW = [
    ("etf outflow", 18), ("net outflow", 18), ("rate hike", 22), ("hike rates", 22), ("hikes", 18),
    ("hawkish", 16), ("tightening", 15), ("sues", 18), ("lawsuit", 16), ("charges", 16),
    ("hack", 20), ("exploit", 20), ("stolen", 18), ("ban", 18), ("sanction", 14),
    ("tariff", 14), ("war", 18), ("attack", 16), ("inflation rises", 16), ("hotter than expected", 14),
    ("plunge", 10), ("selloff", 12), ("liquidation", 12), ("bankrupt", 18),
]


def http_get(url: str, timeout: int = 12) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def clean_html(raw: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", raw or "")
    txt = html.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def parse_pubdate(raw: str) -> int | None:
    if not raw:
        return None
    raw = raw.strip()
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def fetch_rss(feed: dict, cutoff_ms: int) -> list[dict]:
    items = []
    try:
        data = http_get(feed["url"], timeout=12)
        root = ET.fromstring(data)
    except Exception as e:
        print(f"[WARN] 抓取 {feed['name']} 失败: {e}")
        return items

    # RSS 2.0 <item> or Atom <entry>
    nodes = root.findall(".//item")
    is_atom = False
    if not nodes:
        nodes = root.findall(".//{http://www.w3.org/2005/Atom}entry")
        is_atom = True

    for node in nodes[:25]:
        if is_atom:
            title = clean_html(node.findtext("{http://www.w3.org/2005/Atom}title") or "")
            link_el = node.find("{http://www.w3.org/2005/Atom}link")
            link = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
            pub = node.findtext("{http://www.w3.org/2005/Atom}updated") or node.findtext("{http://www.w3.org/2005/Atom}published") or ""
            desc = clean_html(node.findtext("{http://www.w3.org/2005/Atom}summary") or "")
        else:
            title = clean_html(node.findtext("title") or "")
            link = (node.findtext("link") or "").strip()
            pub = node.findtext("pubDate") or node.findtext("{http://purl.org/dc/elements/1.1/}date") or ""
            desc = clean_html(node.findtext("description") or "")

        if not title or not link.startswith("https://"):
            # 兼容 http:// 新华社链接转为 https 或跳过非安全链接
            if link.startswith("http://"):
                link = "https://" + link[7:]
            else:
                continue

        ts = parse_pubdate(pub)
        if not ts or ts < cutoff_ms or ts > int(time.time() * 1000) + 60000:
            continue

        text_blob = f"{title} {desc}"
        if feed["filter"] and not RELEVANCE_RE.search(text_blob):
            continue

        items.append({
            "raw_title": title,
            "raw_desc": desc[:260],
            "source": feed["name"],
            "tier": feed["tier"],
            "reliability": feed["rel"],
            "link": link,
            "time": ts,
            "kind": "官方RSS" if feed["tier"] == "official" else ("官媒RSS" if feed["tier"].startswith("state") else "媒体RSS"),
        })
    print(f"[INFO] {feed['name']}: 命中 {len(items)} 条")
    return items


def fetch_farside_etf(cutoff_ms: int) -> list[dict]:
    """尝试抓取 Farside BTC ETF 最新日净流入/流出数据"""
    url = "https://farside.co.uk/btc/"
    try:
        raw = http_get(url, timeout=10).decode("utf-8", errors="ignore")
        # 寻找表格最后几行日期与 Total 数值
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", raw, re.S | re.I)
        parsed = []
        for r in rows:
            cells = [clean_html(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", r, re.S | re.I)]
            if len(cells) >= 3 and re.match(r"^\d{1,2}\s+[A-Za-z]{3}\s+\d{4}$", cells[0]):
                total_str = cells[-1].replace(",", "").strip()
                if total_str in ("-", "", "0.0", "0"):
                    continue
                neg = total_str.startswith("(") and total_str.endswith(")")
                num_str = total_str.strip("()-")
                try:
                    val = float(num_str) * (-1 if neg else 1)
                except ValueError:
                    continue
                dt = datetime.strptime(cells[0], "%d %b %Y").replace(hour=22, minute=0, tzinfo=timezone.utc)
                ts = int(dt.timestamp() * 1000)
                if ts >= cutoff_ms:
                    parsed.append((cells[0], val, ts))
        if not parsed:
            return []
        d_str, val, ts = parsed[-1]
        direction = "净流入" if val > 0 else "净流出"
        return [{
            "raw_title": f"US Spot Bitcoin ETF {direction} ${abs(val):.1f}M on {d_str}",
            "raw_desc": f"Farside 数据显示 {d_str} 美国现货 BTC ETF 合计{direction} {abs(val):.1f} 百万美元。",
            "source": "Farside ETF明细",
            "tier": "etf",
            "reliability": 90,
            "link": url,
            "time": ts,
            "kind": "资金数据",
            "preset_bias": 1 if val > 0 else -1,
        }]
    except Exception as e:
        print(f"[WARN] Farside ETF 抓取跳过: {e}")
        return []


def has_zh(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


def translate_to_zh(text: str) -> str:
    """免费兜底翻译：将非中文新闻标题/摘要转为简体中文"""
    text = (text or "").strip()
    if not text or has_zh(text):
        return text
    try:
        import urllib.parse
        url = "https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=zh-CN&dt=t&q=" + urllib.parse.quote(text[:450])
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            res = json.loads(r.read().decode("utf-8"))
        out = "".join(seg[0] for seg in res[0] if seg and seg[0]).strip()
        if out:
            return out
    except Exception as e:
        print(f"[WARN] 兜底翻译失败: {e}")
    return text


def rule_score(item: dict) -> dict:
    """路径 B：纯规则引擎（保证输出中文）"""
    blob = f"{item['raw_title']} {item['raw_desc']}".lower()
    rel = item["reliability"]
    tier = item["tier"]

    # 基础主题分
    if tier == "official":
        imp, impact, topic = 74, 70, "官方政策与宏观"
    elif tier == "etf":
        imp, impact, topic = 56, 52, "ETF 资金动向"
    elif tier.startswith("state"):
        imp, impact, topic = 52, 46, "官媒宏观与跨市场"
    else:
        imp, impact, topic = 44, 38, "加密行业动态"

    bull_pts = sum(w for kw, w in BULL_KW if kw in blob)
    bear_pts = sum(w for kw, w in BEAR_KW if kw in blob)

    if "preset_bias" in item:
        bias = item["preset_bias"]
    elif bull_pts > bear_pts and bull_pts >= 12:
        bias = 1
    elif bear_pts > bull_pts and bear_pts >= 12:
        bias = -1
    else:
        bias = 0

    imp = min(96, imp + min(18, max(bull_pts, bear_pts) // 2))
    impact = min(94, impact + min(18, max(bull_pts, bear_pts) // 2))
    score = round((imp * 0.52 + impact * 0.48) * rel / 100)
    bias_txt = "偏多" if bias == 1 else ("偏空" if bias == -1 else "方向未明")

    title_zh = translate_to_zh(item["raw_title"])[:60]
    label = title_zh[:18]
    raw_desc_zh = translate_to_zh(item["raw_desc"]) if item["raw_desc"] else ""
    summary = raw_desc_zh[:120] if raw_desc_zh else f"来源：{item['source']}。"
    return {
        "title": title_zh,
        "label": label,
        "summary": summary,
        "bias": bias,
        "importance": imp,
        "impact": impact,
        "score": score,
        "reason": f"{topic} · {item['source']} · {bias_txt} [规则引擎]",
    }


def call_llm_batch(items: list[dict]) -> list[dict] | None:
    """路径 A：优先调用 Gemini API 或 DeepSeek API（强制纯简体中文输出）"""
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    deepseek_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not gemini_key and not deepseek_key:
        print("[INFO] 未配置 GEMINI_API_KEY 或 DEEPSEEK_API_KEY，跳过大模型路径。")
        return None

    payload_items = [
        {"idx": i, "source": it["source"], "title": it["raw_title"], "desc": it["raw_desc"]}
        for i, it in enumerate(items)
    ]
    prompt = (
        "你是专业的 BTC 与宏观金融新闻分析师。无论输入新闻是哪种语言，所有输出字段（title、label、summary、reason）"
        "必须全部使用简体中文（除 BTC、ETF、SEC、CPI、Fed、OPEC 等常见金融缩写外，禁止保留英文句子）。\n"
        "请严格输出一个 JSON 对象，格式为 {\"items\": [...]}，不要输出任何额外解释。\n"
        "items 数组中每个元素必须包含字段：\n"
        "- idx: 整数，对应输入序号\n"
        "- title: 精炼准确的简体中文新闻标题（不超过32字）\n"
        "- label: 超短中文图上标签（不超过12字）\n"
        "- summary: 简体中文一句式核心摘要（不超过60字）\n"
        "- bias: 1(对BTC偏多)、-1(对BTC偏空) 或 0(中性/方向未明)\n"
        "- importance: 0-100 整数（事件本身重要度）\n"
        "- impact: 0-100 整数（对BTC价格潜在影响）\n"
        "- reason: 简短简体中文判断依据（不超过30字）\n\n"
        f"输入新闻：\n{json.dumps(payload_items, ensure_ascii=False)}"
    )

    try:
        if gemini_key:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={gemini_key}"
            body = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=45) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            text = res["candidates"][0]["content"]["parts"][0]["text"]
        else:
            url = "https://api.deepseek.com/chat/completions"
            body = {
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
                "temperature": 0.2,
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {deepseek_key}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=45) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            text = res["choices"][0]["message"]["content"]

        parsed = json.loads(text)
        if isinstance(parsed, dict):
            parsed = parsed.get("items") or parsed.get("data") or next((v for v in parsed.values() if isinstance(v, list)), None)
        if isinstance(parsed, list):
            print(f"[INFO] 大模型成功研判 {len(parsed)} 条新闻。")
            return parsed
        print(f"[WARN] 大模型返回格式非列表: {str(parsed)[:120]}")
    except Exception as e:
        print(f"[WARN] 大模型调用失败，将自动降级为规则引擎: {e}")
    return None


def main():
    now_ms = int(time.time() * 1000)
    cutoff_ms = now_ms - LOOKBACK_HOURS * 3600 * 1000

    # 读取现有 news.json
    if NEWS_JSON.exists():
        existing = json.loads(NEWS_JSON.read_text(encoding="utf-8"))
    else:
        existing = {"updatedAt": "", "events": [], "macro": {}}

    old_events = existing.get("events", [])
    seen_links = {e.get("link") for e in old_events if e.get("link")}
    seen_titles = {e.get("title") for e in old_events if e.get("title")}

    raw_pool = []
    for f in FEEDS:
        raw_pool.extend(fetch_rss(f, cutoff_ms))
    raw_pool.extend(fetch_farside_etf(cutoff_ms))

    # 过滤已存在链接并按时间倒序取前 20 条新事件做双路分析
    candidates = []
    local_links = set()
    for it in sorted(raw_pool, key=lambda x: x["time"], reverse=True):
        if it["link"] in seen_links or it["link"] in local_links:
            continue
        local_links.add(it["link"])
        candidates.append(it)
    candidates = candidates[:20]

    if not candidates:
        print("[INFO] 本次没有新的待入库新闻，仅刷新 updatedAt。")
    else:
        # 1. 先跑规则引擎
        rule_results = [rule_score(it) for it in candidates]
        # 2. 再跑大模型（批次）
        llm_raw = call_llm_batch(candidates)
        llm_by_idx = {}
        if llm_raw:
            for row in llm_raw:
                if isinstance(row, dict) and isinstance(row.get("idx"), int):
                    llm_by_idx[row["idx"]] = row

        new_events = []
        for idx, it in enumerate(candidates):
            r_res = rule_results[idx]
            l_res = llm_by_idx.get(idx)
            rel = it["reliability"]

            if l_res and l_res.get("title") and l_res.get("bias") in (-1, 0, 1):
                imp = max(0, min(100, int(l_res.get("importance", r_res["importance"]))))
                impact = max(0, min(100, int(l_res.get("impact", r_res["impact"]))))
                bias = int(l_res["bias"])
                score = round((imp * 0.52 + impact * 0.48) * rel / 100)
                conflict_tag = "双路一致" if bias == r_res["bias"] else "双路冲突·以大模型为主"
                ev = {
                    "title": str(l_res["title"])[:60],
                    "label": str(l_res.get("label") or l_res["title"])[:20],
                    "summary": str(l_res.get("summary") or r_res["summary"])[:120],
                    "source": it["source"],
                    "link": it["link"],
                    "kind": it["kind"],
                    "time": it["time"],
                    "bias": bias,
                    "score": score,
                    "importance": imp,
                    "reliability": rel,
                    "impact": impact,
                    "reason": f"{l_res.get('reason', '大模型研判')} [{conflict_tag}]",
                }
            else:
                ev = {
                    "title": r_res["title"],
                    "label": r_res["label"],
                    "summary": r_res["summary"],
                    "source": it["source"],
                    "link": it["link"],
                    "kind": it["kind"],
                    "time": it["time"],
                    "bias": r_res["bias"],
                    "score": r_res["score"],
                    "importance": r_res["importance"],
                    "reliability": rel,
                    "impact": r_res["impact"],
                    "reason": r_res["reason"],
                }

            if ev["title"] not in seen_titles:
                new_events.append(ev)
                seen_titles.add(ev["title"])

        merged = sorted(new_events + old_events, key=lambda x: x["time"], reverse=True)[:MAX_EVENTS]
        existing["events"] = merged
        print(f"[INFO] 新增 {len(new_events)} 条，当前 news.json 共 {len(merged)} 条。")

    # 终极中文兜底：确保 news.json 中所有呈现到网页的 title / label / summary 均为中文
    for ev in existing.get("events", []):
        if not has_zh(ev.get("title", "")):
            ev["title"] = translate_to_zh(ev.get("title", ""))[:60]
        if not has_zh(ev.get("label", "")):
            ev["label"] = (ev.get("title") or translate_to_zh(ev.get("label", "")))[:18]
        if not has_zh(ev.get("summary", "")):
            ev["summary"] = translate_to_zh(ev.get("summary", ""))[:120]

    tz_cn = timezone(timedelta(hours=8))
    existing["updatedAt"] = datetime.now(tz_cn).isoformat(timespec="seconds")
    NEWS_JSON.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
