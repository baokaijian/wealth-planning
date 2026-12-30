"""Append dated, complete index valuations. Never substitute a quote or fetch date."""
import json
import math
import re
import tempfile
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from html import unescape
from io import BytesIO
from pathlib import Path

HISTORY = Path(__file__).with_name("valuation_history.json")
LEGU = "https://www.legulegu.com/stockdata/"
HK_URL = LEGU + "hk-index-overview"
CSI_URL = ("https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/"
           "indices/detail/files/zh_CN/932039factsheet.pdf")
CN = {
    "000015": ("000015.SH", "红利指数"),
    "000300": ("000300.SH", "沪深300"),
    "000510": ("000510.SH", "中证A500"),
    "000688": ("000688.SH", "科创50"),
    "000852": ("000852.SH", "中证1000"),
    "000905": ("000905.SH", "中证500"),
    "H30269": ("H30269.CSI", "红利低波"),
}
HK = {"HKTECH": ("hstech", "恒生科技指数"), "HSHYLV": ("hshylv", "恒生港股通高股息低波动指数")}
US = {"SPX": ("SPY", "State Street SPDR S&P 500 ETF (SPY)"),
      "NDX": ("QQQ", "Invesco QQQ Trust (QQQ)")}
# 股叉叉已拦截自动化访问（403）；改用 Portfolio Visualizer 的 SPY/QQQ 基金基本面
# （Morningstar 口径，TTM PE/PB/股息率，页面标注数据日期，robots 未禁止该路径）。
PV_URL = "https://www.portfoliovisualizer.com/fund-performance?s=y&symbol=SPY&symbols=QQQ"
URLS = {
    **{code: LEGU + "index-basic?indexCode=" + symbol for code, (symbol, _) in CN.items()},
    **{code: HK_URL for code in HK},
    **{code: PV_URL for code in US},
    "932039": CSI_URL,
}
METRICS = ("pe", "pb", "dividend_yield")
NUMBER = r"(\d+(?:\.\d+)?)"
DAY = r"(\d{4}-\d{2}-\d{2})"


def today_cn():
    return datetime.now(timezone(timedelta(hours=8))).date()


def match(pattern, text):
    result = re.search(pattern, text)
    if not result:
        raise ValueError("指数标识、日期或估值字段不匹配")
    return result.groups()


def visible_text(html):
    html = re.sub(r"<(script|style)\b.*?</\1>", "", html, flags=re.S | re.I)
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def parse_csi(text):
    match(r"中证国新央企股东回报指数\s+指数代码\s+932039\b", text)
    match("计算用股本", text)
    year, month, day = match(r"(\d{4})年(\d{1,2})月(\d{1,2})日", text)
    return (date(int(year), int(month), int(day)).isoformat(),
            match(r"滚动市盈率\s+" + NUMBER + r"\s", text)[0],
            match(r"市净率\s+" + NUMBER + r"\s", text)[0],
            match(r"股息率\s+" + NUMBER + "%", text)[0])


def parse(code, raw):
    if code == "932039":
        from pypdf import PdfReader
        page = PdfReader(BytesIO(raw)).pages[0]
        values = parse_csi(page.extract_text(extraction_mode="layout"))
        provider, method = "中证指数月报", "csi_calculation_shares"
    else:
        html = raw.decode("utf-8")
        text = visible_text(html)
        provider, method = "乐咕乐股", "market_cap_weighted"
        if code in CN:
            _, name = CN[code]
            match(r'rel="canonical" href="' + re.escape(URLS[code]) + '"', html)
            values = match(DAY + "，" + name + "的最新加权平均市盈率：" + NUMBER
                           + "，加权平均市净率：" + NUMBER + "，加权平均股息率：" + NUMBER + "，", html)
            match("数据更新时间 " + values[0] + r"\b", text)
        elif code in HK:
            symbol, name = HK[code]
            # Capture only the weighted values inside this card, never the medians.
            card, = match(r'<a class="hk-card" href="/stockdata/hk-index-valuation\?indexCode='
                          + symbol + r'">([\s\S]*?)</a>', html)
            values = match(name + " " + symbol + " 更新至 " + DAY + " 市盈率TTM " + NUMBER
                           + r" 中位 \S+ 市净率PB " + NUMBER + r" 中位 \S+ 股息率TTM " + NUMBER + "%",
                           visible_text(card))
        else:
            symbol, name = US[code]
            provider, method = "Portfolio Visualizer (Morningstar)", "etf_fundamentals_ttm"
            # 只在 Fund Information 表内、按固定行序连续匹配，避免误取页面其他位置的同名标签；
            # 两列固定顺序 SPY、QQQ，表头列序变化时直接失败、保留旧值。
            section, = match(
                r"Fund Information Fund information Name State Street SPDR S&P 500 ETF \(SPY\) "
                r"Invesco QQQ Trust \(QQQ\) (.*?) Performance Summary", text)
            month, day_of_month, year = match(
                r"Fund fundamentals data as of (\d{2})/(\d{2})/(\d{4})", text)
            column = 0 if code == "SPX" else 1
            pairs = [match(label + " " + NUMBER + "%? " + NUMBER, section)
                     for label in (r"Price/Earnings \(TTM\)", r"Price/Book \(TTM\)",
                                   r"Yield \(TTM\)")]
            # 与页面下方 Holdings Based Style Analysis 表的 P/E 交叉核对，不一致则拒绝写入。
            style_pe, = match(r"Weight Yield Expense Ratio P/E Contribution SEC TTM Net Gross "
                              r"Return Risk " + symbol + r" .*? " + NUMBER + r" \$", text)
            if abs(float(pairs[0][column]) - float(style_pe)) > 0.01:
                raise ValueError("PV 两处 P/E 不一致，拒绝写入可疑估值")
            # 宽松合理性区间（fail-closed）：宽基指数 PE/PB/股息率的历史量级之外即保留旧值标红。
            bounds = {"SPX": ((12, 32), (2.5, 7.5), (0.4, 3.5)),
                      "NDX": ((14, 38), (3.5, 11), (0.15, 2.5))}[code]
            for pair, (low, high) in zip(pairs, bounds):
                if not low <= float(pair[column]) <= high:
                    raise ValueError("PV 估值超出合理区间，拒绝写入可疑估值")
            values = (date(int(year), int(month), int(day_of_month)).isoformat(),
                      *(pair[column] for pair in pairs))
    return {
        "date": values[0], "index_code": code,
        **dict(zip(METRICS, map(float, values[1:]))),
        "valuation_source": provider, "source_url": URLS[code], "valuation_method": method,
    }


def validate(row, today):
    day = date.fromisoformat(row["date"])
    if day.isoformat() != row["date"] or day > today or day.weekday() >= 5:
        raise ValueError(f"无效估值日期 {day}")
    for key in METRICS:
        value = row.get(key)
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(f"无效字段 {key}")
    if not (0 < row["pe"] < 1000 and 0 < row["pb"] < 100 and row["dividend_yield"] <= 100):
        raise ValueError("PE、PB 或股息率超出范围")
    return day


def percentiles(row, prior):
    """Use prior observations of the same series, never synthetic gaps or unlabelled legacy data."""
    day = date.fromisoformat(row["date"])
    start = (day - timedelta(days=1095)).isoformat()
    sample = [r for r in prior if r["index_code"] == row["index_code"] and start <= r["date"] < row["date"]
              and r.get("source_url") == row["source_url"]
              and r.get("valuation_method") == row["valuation_method"]]
    # Require a year of coverage before enabling the existing three-year rolling rank.
    monthly = row["valuation_method"] == "csi_calculation_shares"
    periods = {date.fromisoformat(r["date"]).strftime("%Y-%m" if monthly else "%G-%V") for r in sample}
    enough = (len(periods) >= (12 if monthly else 52)
              and min(r["date"] for r in sample) <= (day - timedelta(days=365)).isoformat())
    result = {
        "percentile_window": "3y" if enough else "insufficient_history_neutral",
        "percentile_observation_count": len(sample),
    }
    for key in METRICS:
        result[key + "_percentile_3y"] = (
            round(100 * sum(r[key] < row[key] for r in sample) / len(sample), 2) if enough else 50.0
        )
    return result


def prepare(row, history, today):
    code = row["index_code"]
    day = validate(row, today)
    if (today - day).days > (40 if code == "932039" else 7):
        raise ValueError(f"上游数据过旧 {day}")
    prior = [r for r in history if r["index_code"] == code]
    latest = max(prior, key=lambda r: r["date"], default=None)
    if latest and latest["date"] > row["date"]:
        raise ValueError("上游日期回退")
    if latest and latest["date"] == row["date"]:
        if any(row[k] != latest.get(k) for k in (*METRICS, "source_url", "valuation_method")):
            raise ValueError("同日指标冲突，保留原值待核对")
        return None
    # 美股换源后曾出现整组数值偏移（疑似上游口径变体）：30 天内 PE/PB 相对上一条
    # 记录跳变超过 15% 时拒绝写入、保留旧值标红，待人工核对后再放行。
    if code in US and latest and (day - date.fromisoformat(latest["date"])).days <= 30:
        for key in ("pe", "pb"):
            if abs(row[key] / latest[key] - 1) > 0.15:
                raise ValueError(f"{code} {key} 相对上一条记录跳变超过 15%，拒绝写入可疑估值")

    return {**row, **percentiles(row, prior)}


def freshness(history, today):
    latest = {}
    for row in history:
        code = row["index_code"]
        latest[code] = max(row["date"], latest.get(code, ""))
    missing = sorted(URLS.keys() - latest.keys())
    ages = {k: (today - date.fromisoformat(v)).days for k, v in sorted(latest.items())}
    if missing or any(age < 0 for age in ages.values()):
        raise ValueError(f"估值日期在未来或缺少指数 {missing}")
    worst = max(ages.values())
    status = "stale" if worst > 21 else ("aging" if worst > 7 else "fresh")
    details = [f"{k} 截至 {latest[k]}，滞后 {v} 天" for k, v in ages.items() if v > 7]
    return {
        "status": status, "latest_date": max(latest.values()), "oldest_date": min(latest.values()),
        "stale_days": worst, "indices": sorted(latest), "dates_by_index": dict(sorted(latest.items())),
        "detail": "、".join(details) or "各指数估值均在 7 天内。",
    }


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; wealth-planning-data-refresh/1.0)"})
    with urllib.request.urlopen(request, timeout=60 if url == CSI_URL else 15) as response:
        if response.geturl() != url:
            raise ValueError("数据源地址发生变化")
        data = response.read(4_000_001)
        if len(data) > 4_000_000:
            raise ValueError("估值响应过大，拒绝解析截断内容")
        return data


def refresh(path=HISTORY, fetcher=fetch, today=None, attempts=3):
    today = today or today_cn()
    history = json.loads(path.read_text(encoding="utf-8"))
    if not history or len({(r["index_code"], r["date"]) for r in history}) != len(history):
        raise ValueError("估值历史为空或有重复记录")
    for row in history:
        validate(row, today)
    additions = []
    pending = dict(URLS)
    for attempt in range(attempts):
        if attempt:
            time.sleep(5 * attempt)
        pages = {}
        for code, url in list(pending.items()):
            try:
                if url not in pages:
                    pages[url] = fetcher(url)
                row = prepare(parse(code, pages[url]), history, today)
            except Exception as exc:
                print(f"[valuation] {code} 第 {attempt + 1} 次失败：{exc}", flush=True)
                continue
            if row:
                additions.append(row)
                print(f"[valuation] {code} {row['date']} {row['valuation_source']}", flush=True)
            del pending[code]
        if not pending:
            break

    if additions:
        payload = json.dumps(history + additions, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as out:
            out.write(payload)
        staged = Path(out.name)
        staged.chmod(path.stat().st_mode & 0o777)
        staged.replace(path)
    print(f"[valuation] 新增 {len(additions)} 条，保留旧值的失败项：{', '.join(pending) or '无'}")
    return list(pending)


if __name__ == "__main__":
    raise SystemExit(1 if refresh() else 0)
