import json
import math
import os
import re
import urllib.request
from datetime import datetime, timedelta

from update_valuations import freshness, today_cn


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ASSETS_PATH = os.path.join(SCRIPT_DIR, "assets.json")
OUTPUT_PATH = os.path.join(SCRIPT_DIR, "live_data.json")
QUOTE_URL = "https://qt.gtimg.cn/q={}"
DIVIDEND_URL = "https://fundf10.eastmoney.com/fhsp_{}.html"
DIVIDEND_SOURCE = "eastmoney_fhsp"
TRAILING_WINDOW_DAYS = 365
USER_AGENT = "Mozilla/5.0 (compatible; wealth-planning-data-refresh/1.0)"

# 东方财富“分红送配详情”表格的两种现金分红格式：
#   每10份派现金1.4300元  -> 每份 0.143 元（除以 10）
#   每份派现金0.0500元    -> 每份 0.05 元（除以 1）
_DIVIDEND_PATTERNS = (
    (
        re.compile(
            r"<tr[^>]*>\s*<td[^>]*>\s*\d{4}年\s*</td>\s*<td[^>]*>\s*(\d{4}-\d{2}-\d{2})\s*</td>"
            r"\s*<td[^>]*>\s*(\d{4}-\d{2}-\d{2})\s*</td>\s*<td[^>]*>\s*每\s*10\s*份派现金\s*([0-9.]+)\s*元\s*</td>",
            re.IGNORECASE,
        ),
        10.0,
    ),
    (
        re.compile(
            r"<tr[^>]*>\s*<td[^>]*>\s*\d{4}年\s*</td>\s*<td[^>]*>\s*(\d{4}-\d{2}-\d{2})\s*</td>"
            r"\s*<td[^>]*>\s*(\d{4}-\d{2}-\d{2})\s*</td>\s*<td[^>]*>\s*每\s*份派现金\s*([0-9.]+)\s*元\s*</td>",
            re.IGNORECASE,
        ),
        1.0,
    ),
)
_DIVIDEND_TABLE_PATTERN = re.compile(
    r"<table[^>]*class=['\"][^'\"]*\bcfxq\b[^'\"]*['\"][^>]*>(.*?)</table>",
    re.S | re.I,
)
_EMPTY_DIVIDEND_MARKER_PATTERN = re.compile(r"暂无分红信息|暂无分红数据|暂无分红")


def load_assets(assets_path=ASSETS_PATH):
    with open(assets_path, "r", encoding="utf-8") as file:
        return json.load(file)


def _normalize_iso_date(raw_value):
    if not isinstance(raw_value, str):
        return None
    text = raw_value.strip()
    if len(text) != 10:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def normalize_distribution_event(raw_event, default_source=None):
    """校验并标准化单条已核实分红事件（除息日、每份金额、来源）。"""
    if not isinstance(raw_event, dict):
        return None
    ex_date = _normalize_iso_date(raw_event.get("ex_date"))
    if not ex_date:
        return None
    raw_cash = raw_event.get("cash_per_unit")
    if isinstance(raw_cash, bool) or raw_cash is None:
        return None
    try:
        cash_per_unit = float(raw_cash)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(cash_per_unit) or cash_per_unit <= 0:
        return None
    cash_per_unit = round(cash_per_unit, 6)
    if cash_per_unit <= 0:
        return None

    raw_source = raw_event.get("source")
    if not isinstance(raw_source, str) or not raw_source.strip():
        raw_source = default_source
    if not isinstance(raw_source, str) or not raw_source.strip():
        return None

    normalized = {
        "ex_date": ex_date,
        "cash_per_unit": cash_per_unit,
        "source": raw_source.strip(),
    }
    registration_date = _normalize_iso_date(raw_event.get("registration_date"))
    if registration_date:
        normalized["registration_date"] = registration_date
    return normalized


def deduplicate_distribution_events(events):
    """按 (ex_date, cash_per_unit) 去重并按除息日升序排列。"""
    merged = {}
    for raw_event in events or []:
        event = normalize_distribution_event(raw_event)
        if not event:
            continue
        key = (event["ex_date"], event["cash_per_unit"])
        existing = merged.get(key)
        if existing is None:
            merged[key] = dict(event)
        else:
            updated = dict(existing)
            if event.get("source"):
                updated["source"] = event["source"]
            if event.get("registration_date"):
                updated["registration_date"] = event["registration_date"]
            merged[key] = updated
    return sorted(
        merged.values(),
        key=lambda item: (item["ex_date"], item["cash_per_unit"], item["source"]),
    )


def merge_distribution_events(persisted_events, fetched_events):
    """合并已持久化事件与最新核实事件，并严格去重。"""
    combined = list(persisted_events or [])
    combined.extend(fetched_events or [])
    return deduplicate_distribution_events(combined)


def load_persisted_distribution_events(output_path=OUTPUT_PATH):
    """从既有 live_data.json 加载按证券代码持久化的已验证分红明细。

    严格只读取显式持久化的分红事件明细（必须包含除息日、每份金额、来源），
    绝不从旧汇总字段（trailing_12m_cash_per_unit/yield/distribution_months 等）反推明细。
    """
    if not output_path or not os.path.exists(output_path):
        return {}
    try:
        with open(output_path, "r", encoding="utf-8") as file:
            payload = json.load(file)
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}

    persisted_by_code = {}
    top_level = payload.get("verified_distributions")
    if isinstance(top_level, dict):
        for code, raw_events in top_level.items():
            if isinstance(raw_events, list):
                cleaned = deduplicate_distribution_events(raw_events)
                if cleaned:
                    persisted_by_code[str(code)] = cleaned

    data_section = payload.get("data")
    if isinstance(data_section, dict):
        for code, record in data_section.items():
            if not isinstance(record, dict):
                continue
            code_str = str(code)
            extra_events = []
            for field_name in ("verified_distributions", "trailing_12m_distributions"):
                raw_list = record.get(field_name)
                if isinstance(raw_list, list):
                    extra_events.extend(raw_list)
            if extra_events:
                merged = merge_distribution_events(persisted_by_code.get(code_str, []), extra_events)
                if merged:
                    persisted_by_code[code_str] = merged

    return persisted_by_code


def exchange_prefix(code):
    return "sh" if str(code).startswith(("5", "6")) else "sz"


def fetch_text(url, encoding="utf-8"):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read().decode(encoding, errors="replace")


def parse_quote_time(raw_value):
    try:
        return datetime.strptime(raw_value, "%Y%m%d%H%M%S")
    except (TypeError, ValueError):
        return None


def fetch_quotes(assets):
    sec_ids = [f"{exchange_prefix(item['code'])}{item['code']}" for item in assets]
    payload = fetch_text(QUOTE_URL.format(",".join(sec_ids)), "gbk")
    quotes = {}

    for line in payload.splitlines():
        if "=" not in line:
            continue
        variable, content = line.split("=", 1)
        code = variable.strip().replace("v_sh", "").replace("v_sz", "")
        fields = content.strip().strip('";').split("~")
        if len(fields) < 35:
            continue
        try:
            price = float(fields[3])
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue

        quote_time = parse_quote_time(fields[30])
        quotes[code] = {
            "name": fields[1],
            "price": price,
            "previous_close": float(fields[4]) if fields[4] else None,
            "open": float(fields[5]) if fields[5] else None,
            "high": float(fields[33]) if fields[33] else None,
            "low": float(fields[34]) if fields[34] else None,
            "price_source": "tencent_realtime_quote",
            "price_as_of": quote_time.strftime("%Y-%m-%d %H:%M:%S") if quote_time else "",
        }
    return quotes


def parse_distribution_events(html, source=DIVIDEND_SOURCE):
    """从详情页 HTML 提取现金分配；页面出现分红文案却无法解析时显式失败。"""
    raw_events = []
    for pattern, unit_scale in _DIVIDEND_PATTERNS:
        for registration_date, ex_date, amount in pattern.findall(html or ""):
            try:
                cash_per_unit = float(amount) / unit_scale
            except (TypeError, ValueError):
                continue
            normalized = normalize_distribution_event(
                {
                    "registration_date": registration_date,
                    "ex_date": ex_date,
                    "cash_per_unit": cash_per_unit,
                    "source": source,
                }
            )
            if normalized:
                raw_events.append(normalized)
    events = deduplicate_distribution_events(raw_events)
    if not events and re.search(r"派\s*现金", html or ""):
        raise ValueError("分红页面含现金分配记录，但当前解析规则未能识别，可能是上游页面结构已变化")
    return events


def parse_distribution_html(html, source=DIVIDEND_SOURCE):
    """解析东方财富分红送配详情页 HTML，返回带确认状态的结构化结果。

    状态分类：
      verified          解析出至少一条合法现金分红明细
      confirmed_empty   解析到完整的分红详情表且明确标注“暂无分红信息”
      unconfirmed_empty 响应为空、缺表、被拦截或格式变更，无法确认是否无分红
      fetch_failed      页面包含派现金文案但解析规则未识别（结构变化）
    """
    if not isinstance(html, str) or not html.strip():
        return {
            "events": [],
            "status": "unconfirmed_empty",
            "confirmed": False,
            "error": "empty response body from dividend source",
            "source": source,
        }

    try:
        events = parse_distribution_events(html, source=source)
    except ValueError as error:
        return {
            "events": [],
            "status": "fetch_failed",
            "confirmed": False,
            "error": str(error),
            "source": source,
        }

    if events:
        return {
            "events": events,
            "status": "verified",
            "confirmed": True,
            "error": None,
            "source": source,
        }

    table_match = _DIVIDEND_TABLE_PATTERN.search(html)
    if table_match:
        table_html = table_match.group(1)
        if "除息日" in table_html and _EMPTY_DIVIDEND_MARKER_PATTERN.search(table_html):
            return {
                "events": [],
                "status": "confirmed_empty",
                "confirmed": True,
                "error": None,
                "source": source,
            }

    return {
        "events": [],
        "status": "unconfirmed_empty",
        "confirmed": False,
        "error": "dividend source returned no parseable cash distributions without confirmed empty marker",
        "source": source,
    }


def fetch_distribution_events(code, text_fetcher=None):
    """抓取并解析东方财富分红送配详情页，返回结构化抓取结果。"""
    fetcher = text_fetcher or fetch_text
    try:
        html = fetcher(DIVIDEND_URL.format(code))
    except Exception as error:
        return {
            "events": [],
            "status": "fetch_failed",
            "confirmed": False,
            "error": str(error) or error.__class__.__name__,
            "source": DIVIDEND_SOURCE,
        }
    return parse_distribution_html(html, source=DIVIDEND_SOURCE)


def reconcile_distribution_events(persisted_events, fetch_result):
    """结合历史已验证分红明细与本次抓取结果，决定保留、合并与覆盖完整性标记。

    规则：
    1. 抓取失败或无法确认的空响应不得覆盖已验证历史事件，并标记覆盖不完整。
    2. 若已有已验证历史事件而数据源突然宣称“暂无分红信息”，按无法确认的空响应处理。
    3. 恢复并核实到事件后，与历史已验证事件合并去重，恢复完整覆盖标记。
    """
    persisted = deduplicate_distribution_events(persisted_events)
    if isinstance(fetch_result, dict):
        status = fetch_result.get("status")
        fetched_events = deduplicate_distribution_events(fetch_result.get("events") or [])
        fetch_error = fetch_result.get("error") or ""
    else:
        status = "fetch_failed"
        fetched_events = []
        fetch_error = "invalid dividend fetch result"

    if status == "verified" and fetched_events:
        return {
            "persisted_events": merge_distribution_events(persisted, fetched_events),
            "distribution_coverage": "complete",
            "distribution_coverage_incomplete": False,
            "distribution_fetch_status": "verified",
            "distribution_fetch_error": "",
        }

    if status == "confirmed_empty":
        if persisted:
            return {
                "persisted_events": persisted,
                "distribution_coverage": "incomplete",
                "distribution_coverage_incomplete": True,
                "distribution_fetch_status": "unconfirmed_empty",
                "distribution_fetch_error": (
                    "dividend source reported empty history contradicting previously verified distributions"
                ),
            }
        return {
            "persisted_events": [],
            "distribution_coverage": "complete",
            "distribution_coverage_incomplete": False,
            "distribution_fetch_status": "confirmed_empty",
            "distribution_fetch_error": "",
        }

    if status == "fetch_failed":
        return {
            "persisted_events": persisted,
            "distribution_coverage": "incomplete",
            "distribution_coverage_incomplete": True,
            "distribution_fetch_status": "fetch_failed",
            "distribution_fetch_error": fetch_error or "dividend source fetch failed",
        }

    return {
        "persisted_events": persisted,
        "distribution_coverage": "incomplete",
        "distribution_coverage_incomplete": True,
        "distribution_fetch_status": "unconfirmed_empty",
        "distribution_fetch_error": fetch_error or "dividend source returned unconfirmed empty response",
    }


def trailing_distribution_summary(
    events,
    price,
    as_of,
    coverage="complete",
    fetch_status="verified",
    fetch_error="",
):
    """基于近365天窗口内的已核实历史分红明细与最新价格计算汇总指标。

    每条事件严格按除息日 (start_date < ex_date <= as_of_date) 逐条过期，
    仅反映历史已实现现金分配，不将历史分红假设为未来承诺。
    """
    as_of_date = as_of.date() if isinstance(as_of, datetime) else as_of
    start_date = as_of_date - timedelta(days=TRAILING_WINDOW_DAYS)
    deduped = deduplicate_distribution_events(events)
    trailing = []
    for event in deduped:
        try:
            ex_date = datetime.strptime(event["ex_date"], "%Y-%m-%d").date()
        except (KeyError, ValueError):
            continue
        if start_date < ex_date <= as_of_date:
            trailing.append(event)

    cash_per_unit = round(sum(item["cash_per_unit"] for item in trailing), 6)
    distribution_yield = round(cash_per_unit / price * 100, 4) if trailing and price > 0 else None
    month_amounts = {}
    for event in trailing:
        month = str(int(event["ex_date"][5:7]))
        month_amounts[month] = month_amounts.get(month, 0.0) + event["cash_per_unit"]
    distribution_months = {
        month: round(amount / cash_per_unit, 6)
        for month, amount in sorted(month_amounts.items(), key=lambda pair: int(pair[0]))
    } if cash_per_unit > 0 else {}

    coverage_incomplete = coverage != "complete"
    return {
        "yield": distribution_yield,
        "impliedYield": distribution_yield,
        "yield_method": "trailing_12m_cash_distributions" if trailing else "no_cash_distribution_in_trailing_12m",
        "trailing_12m_cash_per_unit": cash_per_unit,
        "distribution_count": len(trailing),
        "distribution_as_of": max((item["ex_date"] for item in trailing), default=""),
        "distribution_months": distribution_months,
        "distribution_coverage": "incomplete" if coverage_incomplete else "complete",
        "distribution_coverage_incomplete": coverage_incomplete,
        "distribution_fetch_status": fetch_status,
        "distribution_fetch_error": fetch_error or "",
        "trailing_12m_distributions": trailing,
    }


def build_data_quality_report(assets, records, fetch_errors=None):
    """生成数据质量报告，突出分红采集异常/覆盖不完整，以及“声明为稳定现金流但近12个月无真实分红”的资产。

    这类资产在界面上会静默回退到 estimated_yield 规划假设；为了不让用户误以为
    现金流来自真实分红或将历史分红当成未来承诺，必须显式告警。
    """
    fetch_errors = fetch_errors or {}
    alerts = []
    for asset in assets:
        code = str(asset["code"])
        income_type = asset.get("income_type")
        record = records.get(code) or {}
        coverage_incomplete = bool(record.get("distribution_coverage_incomplete"))
        fetch_status = record.get("distribution_fetch_status") or ""
        fetch_error = fetch_errors.get(code) or record.get("distribution_fetch_error") or ""

        if coverage_incomplete or fetch_error:
            reason = (
                "dividend_source_unconfirmed_empty"
                if fetch_status == "unconfirmed_empty"
                else "dividend_source_fetch_failed"
            )
            retained_count = int(record.get("distribution_count") or 0)
            if retained_count > 0:
                retention_note = (
                    f"覆盖不完整，已保留365天窗口内 {retained_count} 条已核实历史分红明细并按最新价格重算"
                    "（历史分红不代表未来承诺）。"
                )
            else:
                retention_note = (
                    "覆盖不完整，365天窗口内无已核实历史分红明细（历史分红不代表未来承诺）。"
                )
            detail = f"{fetch_error}；{retention_note}" if fetch_error else retention_note
            alerts.append(
                {
                    "code": code,
                    "name": asset.get("name", ""),
                    "income_type": income_type,
                    "declared_yield": asset.get("estimated_yield"),
                    "severity": "error",
                    "reason": reason,
                    "coverage": "incomplete",
                    "detail": detail,
                }
            )
        elif (
            income_type in ("dividend", "cash_interest")
            and record.get("yield_method") == "no_cash_distribution_in_trailing_12m"
        ):
            alerts.append(
                {
                    "code": code,
                    "name": asset.get("name", ""),
                    "income_type": income_type,
                    "declared_yield": asset.get("estimated_yield"),
                    "severity": "warning",
                    "reason": "no_verified_cash_distribution_in_trailing_12m",
                    "detail": "该资产近12个月在分红数据源中无真实现金分配记录，界面使用的收益率是规划假设，不是可核验的实际分红，亦不构成未来分红承诺。",
                }
            )
    return alerts


def valuation_freshness_report():
    """以各指数最近数据日中最旧的一项确定告警级别。"""
    try:
        with open(os.path.join(SCRIPT_DIR, "valuation_history.json"), encoding="utf-8") as file:
            return freshness(json.load(file), today_cn())
    except (OSError, KeyError, TypeError, ValueError) as error:
        return {"status": "error", "detail": f"估值历史校验失败：{error}"}


def _atomic_write_json(path, payload):
    parent_dir = os.path.dirname(os.path.abspath(path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False, indent=4)
    os.replace(tmp_path, path)


def fetch_live_data(
    assets_path=None,
    output_path=None,
    quote_fetcher=None,
    dividend_fetcher=None,
    now=None,
):
    try:
        resolved_assets_path = assets_path or ASSETS_PATH
        resolved_output_path = output_path or OUTPUT_PATH
        resolved_quote_fetcher = quote_fetcher or fetch_quotes
        resolved_dividend_fetcher = dividend_fetcher or fetch_distribution_events
        run_now = now or datetime.now()

        assets = load_assets(resolved_assets_path)
        quotes = resolved_quote_fetcher(assets)
        if not quotes:
            raise RuntimeError("quote source returned no usable records")

        persisted_by_code = load_persisted_distribution_events(resolved_output_path)
        verified_distributions = {
            code: list(events) for code, events in persisted_by_code.items()
        }

        result = {}
        quote_times = []
        fetch_errors = {}
        for asset in assets:
            code = str(asset["code"])
            quote = quotes.get(code)
            if not quote:
                raise RuntimeError(f"quote source returned no usable record for {code}")
            as_of = parse_quote_time(
                str(quote.get("price_as_of", "")).replace("-", "").replace(":", "").replace(" ", "")
            )
            as_of = as_of or run_now
            if quote.get("price_as_of"):
                quote_times.append(quote["price_as_of"])

            fetch_result = resolved_dividend_fetcher(code)
            reconciled = reconcile_distribution_events(
                persisted_by_code.get(code, []),
                fetch_result,
            )
            verified_distributions[code] = reconciled["persisted_events"]
            if reconciled["distribution_fetch_error"]:
                fetch_errors[code] = reconciled["distribution_fetch_error"]

            distributions = trailing_distribution_summary(
                reconciled["persisted_events"],
                quote["price"],
                as_of,
                coverage=reconciled["distribution_coverage"],
                fetch_status=reconciled["distribution_fetch_status"],
                fetch_error=reconciled["distribution_fetch_error"],
            )
            result[code] = {**quote, **distributions}

        data_quality = build_data_quality_report(assets, result, fetch_errors)
        valuation_freshness = valuation_freshness_report()
        output = {
            "status": "success",
            "timestamp": max(quote_times) if quote_times else run_now.strftime("%Y-%m-%d %H:%M:%S"),
            "data": result,
            "verified_distributions": verified_distributions,
            "methodology": {
                "price": "exchange quote snapshot",
                "yield": "verified historical cash distributions with ex-dates in the trailing 365 days divided by latest price; historical distributions do not guarantee future payouts",
                "fallback": "null yield means no verified trailing cash distribution; the UI may show a clearly labelled planning assumption",
                "distribution_persistence": (
                    "verified per-security dividend events (ex_date, cash_per_unit, source) are persisted; "
                    "fetch failures or unconfirmed empty responses never overwrite historical events, "
                    "retain verified events within the 365-day window with incomplete coverage flagged, "
                    "deduplicate on recovery, and expire events individually after 365 days"
                ),
            },
            "data_quality": {
                "generated_at": run_now.strftime("%Y-%m-%d %H:%M:%S"),
                "assets_checked": len(assets),
                "unverified_stable_cashflow_count": sum(
                    1 for alert in data_quality if alert["severity"] == "warning"
                ),
                "fetch_error_count": sum(1 for alert in data_quality if alert["severity"] == "error"),
                "incomplete_coverage_count": sum(
                    1 for record in result.values() if record.get("distribution_coverage_incomplete")
                ),
                "alerts": data_quality,
            },
            "valuation_freshness": valuation_freshness,
        }

        _atomic_write_json(resolved_output_path, output)

        print("Live data updated successfully at:", output["timestamp"])
        print(f"Updated {len(result)} verified quote records.")
        warnings = output["data_quality"]["alerts"]
        if warnings:
            print(f"⚠️ 数据质量告警 {len(warnings)} 条：")
            for alert in warnings:
                print(
                    f"  [{alert['severity']}] {alert['code']} {alert['name']} "
                    f"({alert['income_type']}): {alert['reason']}"
                )
        if valuation_freshness.get("status") in ("stale", "aging", "missing", "error"):
            print(f"⚠️ 估值数据新鲜度：{valuation_freshness.get('detail', valuation_freshness.get('status'))}")
        return True
    except Exception as error:
        print("Error fetching live data:", error)
        return False


if __name__ == "__main__":
    raise SystemExit(0 if fetch_live_data() else 1)
