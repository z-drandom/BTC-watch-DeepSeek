#!/usr/bin/env python3
"""
BTC-watch-Google 美股行情抓取脚本 (ANT & NVDA)
在 GitHub Actions 服务端运行（无浏览器 CORS 限制）：
- 若配置 TIINGO_API_KEY：优先从 Tiingo 拉取超长历史日线（最高 30 年+）
- 日内分时 (1m/5m/1h) 与兜底日线：从 Yahoo Finance 服务端接口拉取
- 若配置 FINNHUB_API_KEY：补充 Finnhub 实时最新报价 (/quote)
输出到仓库根目录 equities.json，供前端稳定加载
"""

import json
import os
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EQUITIES_JSON = ROOT / "equities.json"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36"

SYMBOLS = ["ANT", "NVDA"]
INTERVALS = [
    ("1m", "5d"),
    ("5m", "60d"),
    ("1h", "6mo"),
    ("1d", "10y"),
]


def http_get_json(url: str, headers: dict | None = None, timeout: int = 15) -> dict | list:
    h = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_tiingo_daily(sym: str, api_key: str) -> list[list] | None:
    url = f"https://api.tiingo.com/tiingo/daily/{sym}/prices?startDate=1999-01-01&token={api_key}"
    try:
        rows = http_get_json(url, timeout=20)
        bars = []
        for r in rows:
            dt = datetime.fromisoformat(r["date"].replace("Z", "+00:00"))
            ts = int(dt.timestamp())
            o = r.get("adjOpen") or r.get("open")
            h = r.get("adjHigh") or r.get("high")
            l = r.get("adjLow") or r.get("low")
            c = r.get("adjClose") or r.get("close")
            v = r.get("adjVolume") or r.get("volume") or 0
            if o and h and l and c and o > 0 and c > 0:
                bars.append([ts, round(o, 4), round(h, 4), round(l, 4), round(c, 4), int(v)])
        print(f"[INFO] Tiingo {sym} 1d: {len(bars)} 根")
        return bars if bars else None
    except Exception as e:
        print(f"[WARN] Tiingo {sym} 1d 失败: {e}")
        return None


def fetch_finnhub_quote(sym: str, api_key: str) -> tuple[float, int] | None:
    url = f"https://finnhub.io/api/v1/quote?symbol={sym}&token={api_key}"
    try:
        d = http_get_json(url, timeout=10)
        if d.get("c") and d.get("t"):
            return float(d["c"]), int(d["t"])
    except Exception as e:
        print(f"[WARN] Finnhub quote {sym} 失败: {e}")
    return None


def fetch_yahoo_chart(sym: str, interval: str, range_str: str) -> dict | None:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval={interval}&range={range_str}"
    try:
        res = http_get_json(url, timeout=15)
        r0 = res["chart"]["result"][0]
        meta = r0["meta"]
        ts_list = r0.get("timestamp") or []
        q = r0["indicators"]["quote"][0]
        bars = []
        for i, t in enumerate(ts_list):
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
            v = q["volume"][i] if q.get("volume") and q["volume"][i] is not None else 0
            if o and h and l and c and o > 0 and h > 0 and l > 0 and c > 0:
                bars.append([int(t), round(o, 4), round(h, 4), round(l, 4), round(c, 4), int(v)])
        if not bars:
            return None
        return {
            "bars": bars,
            "stamp": int(meta.get("regularMarketTime") or bars[-1][0]),
            "price": float(meta.get("regularMarketPrice") or bars[-1][4]),
        }
    except Exception as e:
        print(f"[WARN] Yahoo {sym} {interval} 失败: {e}")
        return None


def main():
    tiingo_key = os.environ.get("TIINGO_API_KEY", "").strip()
    finnhub_key = os.environ.get("FINNHUB_API_KEY", "").strip()

    old_data = {}
    if EQUITIES_JSON.exists():
        try:
            old_data = json.loads(EQUITIES_JSON.read_text(encoding="utf-8"))
        except Exception:
            old_data = {}

    out = {"updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"), "quotes": old_data.get("quotes", {})}

    for sym in SYMBOLS:
        fh_q = fetch_finnhub_quote(sym, finnhub_key) if finnhub_key else None
        for interval, range_str in INTERVALS:
            key = f"{sym}{interval}"
            item = fetch_yahoo_chart(sym, interval, range_str)
            if interval == "1d" and tiingo_key:
                t_bars = fetch_tiingo_daily(sym, tiingo_key)
                if t_bars:
                    item = item or {"stamp": t_bars[-1][0], "price": t_bars[-1][4]}
                    item["bars"] = t_bars
            if item:
                if fh_q:
                    item["price"], item["stamp"] = fh_q[0], fh_q[1]
                out["quotes"][key] = item
                print(f"[OK] {key}: {len(item['bars'])} bars, price={item['price']}")
            else:
                print(f"[KEEP] {key}: 保留旧缓存")

    EQUITIES_JSON.write_text(json.dumps(out, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"[DONE] 已写入 {EQUITIES_JSON}")


if __name__ == "__main__":
    main()
