import json
import sys
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from update_valuations import METRICS, URLS, freshness, percentiles, today_cn, validate

REQUIRED_ASSET_FIELDS = {
    "code", "name", "type", "role", "target_index_code", "market",
    "volatility_level", "income_type", "rebalance_band", "weight",
    "estimated_yield", "estimated_return", "distribution_months",
    "strategy_note", "risk_note"
}
VERIFIED_PERCENTILE_FIELDS = {key + "_percentile_3y" for key in METRICS}
RISK_PREMIUM_OBSERVATION_ASSETS = {
    "512100": ("small_cap", "000852"),
    "513180": ("china_offshore_growth", "HKTECH"),
}


def main():
    assets = json.loads((ROOT / "assets.json").read_text(encoding="utf-8"))
    live = json.loads((ROOT / "live_data.json").read_text(encoding="utf-8"))
    history = json.loads((ROOT / "valuation_history.json").read_text(encoding="utf-8"))
    rules = json.loads((ROOT / "planning_rules.json").read_text(encoding="utf-8"))
    presets = json.loads((ROOT / "strategy_presets.json").read_text(encoding="utf-8"))
    errors = []
    warnings = []
    codes = set()
    for index, asset in enumerate(assets):
        missing = REQUIRED_ASSET_FIELDS - set(asset)
        if missing:
            errors.append(f"assets[{index}] 缺少字段: {sorted(missing)}")
        code = str(asset.get("code", ""))
        if code in codes:
            errors.append(f"资产代码重复: {code}")
        codes.add(code)
        months_total = sum(float(value) for value in asset.get("distribution_months", {}).values())
        # 月度比例通常保留三位小数，允许累计产生不超过 0.5% 的舍入差。
        if asset.get("distribution_months") and abs(months_total - 1.0) > 0.005:
            errors.append(f"{code} distribution_months 合计为 {months_total}")
    total_weight = sum(float(asset.get("weight", 0.0)) for asset in assets)
    if abs(total_weight - 100.0) > 1e-8:
        errors.append(f"默认权重合计为 {total_weight}，应为 100")
    assets_by_code = {str(asset.get("code")): asset for asset in assets}
    for code, (role, target_index) in RISK_PREMIUM_OBSERVATION_ASSETS.items():
        asset = assets_by_code.get(code, {})
        if asset.get("role") != role or asset.get("target_index_code") != target_index:
            errors.append(f"{code} 风险溢价观察位角色或目标指数配置错误")
        if float(asset.get("weight", -1.0)) != 0.0:
            errors.append(f"{code} 应保持 0% 观察位，不能自动进入默认组合")
    if live.get("status") != "success" or not isinstance(live.get("data"), dict):
        errors.append("live_data.json 状态或 data 结构无效")
    missing_live = codes - set(live.get("data", {}))
    if missing_live:
        errors.append(f"live_data.json 缺少资产: {sorted(missing_live)}")
    for code, record in live.get("data", {}).items():
        if not isinstance(record.get("price"), (int, float)) or record.get("price", 0) <= 0:
            errors.append(f"live_data.json {code} 缺少有效价格")
        if not record.get("price_as_of"):
            errors.append(f"live_data.json {code} 缺少价格时间")
        if record.get("yield_method") == "implied_from_reference_distribution":
            errors.append(f"live_data.json {code} 仍使用参考价格反推收益率")
        if "trailing_12m_distributions" in record:
            trailing_events = record.get("trailing_12m_distributions")
            if not isinstance(trailing_events, list):
                errors.append(f"live_data.json {code} trailing_12m_distributions 必须为数组")
            else:
                if len(trailing_events) != record.get("distribution_count"):
                    errors.append(f"live_data.json {code} distribution_count 与 trailing_12m_distributions 数量不一致")
                seen_trailing = set()
                for idx, ev in enumerate(trailing_events):
                    ex_d = ev.get("ex_date") if isinstance(ev, dict) else None
                    cash_v = ev.get("cash_per_unit") if isinstance(ev, dict) else None
                    src = ev.get("source") if isinstance(ev, dict) else None
                    if not isinstance(ex_d, str) or len(ex_d) != 10:
                        errors.append(f"live_data.json {code} trailing_12m_distributions[{idx}] 缺少合法 ex_date")
                    if isinstance(cash_v, bool) or not isinstance(cash_v, (int, float)) or cash_v <= 0:
                        errors.append(f"live_data.json {code} trailing_12m_distributions[{idx}] 缺少正数 cash_per_unit")
                    if not isinstance(src, str) or not src.strip():
                        errors.append(f"live_data.json {code} trailing_12m_distributions[{idx}] 缺少来源 source")
                    if isinstance(ex_d, str) and isinstance(cash_v, (int, float)) and not isinstance(cash_v, bool):
                        dedup_key = (ex_d, round(float(cash_v), 6))
                        if dedup_key in seen_trailing:
                            errors.append(f"live_data.json {code} trailing_12m_distributions 存在重复事件 {dedup_key}")
                        seen_trailing.add(dedup_key)
        if record.get("distribution_coverage_incomplete"):
            warnings.append(
                f"live_data.json {code} 分红覆盖不完整（{record.get('distribution_fetch_status', 'unknown')}），已保留365天内已核实历史分红明细"
            )
    if "verified_distributions" in live:
        verified_map = live.get("verified_distributions")
        if not isinstance(verified_map, dict):
            errors.append("live_data.json verified_distributions 必须为对象")
        else:
            for code, ev_list in verified_map.items():
                if not isinstance(ev_list, list):
                    errors.append(f"live_data.json verified_distributions[{code}] 必须为数组")
                    continue
                seen_keys = set()
                for idx, ev in enumerate(ev_list):
                    ex_d = ev.get("ex_date") if isinstance(ev, dict) else None
                    cash_v = ev.get("cash_per_unit") if isinstance(ev, dict) else None
                    src = ev.get("source") if isinstance(ev, dict) else None
                    if not isinstance(ex_d, str) or len(ex_d) != 10:
                        errors.append(f"live_data.json verified_distributions[{code}][{idx}] 缺少合法 ex_date")
                    if isinstance(cash_v, bool) or not isinstance(cash_v, (int, float)) or cash_v <= 0:
                        errors.append(f"live_data.json verified_distributions[{code}][{idx}] 缺少正数 cash_per_unit")
                    if not isinstance(src, str) or not src.strip():
                        errors.append(f"live_data.json verified_distributions[{code}][{idx}] 缺少来源 source")
                    if isinstance(ex_d, str) and isinstance(cash_v, (int, float)) and not isinstance(cash_v, bool):
                        dedup_key = (ex_d, round(float(cash_v), 6))
                        if dedup_key in seen_keys:
                            errors.append(f"live_data.json verified_distributions[{code}] 存在重复事件 {dedup_key}")
                        seen_keys.add(dedup_key)
    quote_dates = []
    for record in live.get("data", {}).values():
        try:
            quote_dates.append(datetime.strptime(record.get("price_as_of", "")[:10], "%Y-%m-%d"))
        except (TypeError, ValueError):
            pass
    if quote_dates:
        oldest_quote_age = (datetime.now() - min(quote_dates)).days
        if oldest_quote_age > 14:
            errors.append(f"live_data.json 最旧行情已滞后 {oldest_quote_age} 天，自动更新可能已停止")
        elif oldest_quote_age > 4:
            warnings.append(f"live_data.json 最旧行情已滞后 {oldest_quote_age} 天，请确认是否处于长假/休市")
    today = today_cn()
    seen = set()
    for index, item in enumerate(history):
        try:
            validate(item, today)
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(f"valuation_history[{index}] {exc}")
        key = (item.get("index_code"), item.get("date"))
        if key in seen:
            errors.append(f"重复估值 {key}")
        seen.add(key)
        if not item.get("index_code") or not item.get("date"):
            errors.append(f"valuation_history[{index}] 缺少 index_code/date")
        for field in VERIFIED_PERCENTILE_FIELDS & set(item):
            value = item.get(field)
            if not isinstance(value, (int, float)) or not 0 <= value <= 100:
                errors.append(f"valuation_history[{index}] {field} 不在 0-100")
    history_codes = {str(item.get("index_code")) for item in history}
    if {"588000", "HSHDY"} & history_codes:
        errors.append("valuation_history.json 仍使用 ETF/错误别名作为指数代码")
    # 0% 观察位允许先进入候选池；只要默认或任一预设启用，就必须先有估值历史。
    preset_items = presets.get("presets", {})
    active_codes = {
        str(asset.get("code"))
        for asset in assets
        if float(asset.get("weight", 0.0)) > 0
        or any(float(preset.get("weights", {}).get(str(asset.get("code")), 0.0)) > 0 for preset in preset_items.values())
    }
    asset_targets = {
        str(asset.get("target_index_code"))
        for asset in assets
        if asset.get("target_index_code") and str(asset.get("code")) in active_codes
    }
    missing_target_history = asset_targets - history_codes
    if missing_target_history:
        errors.append(f"估值历史缺少目标指数: {sorted(missing_target_history)}")
    if errors:
        print("\n".join(errors))
        return 1
    for code, url in URLS.items():
        rows = [r for r in history if r["index_code"] == code]
        if not rows:
            errors.append(f"{code} 缺少估值记录")
            continue
        item = max(rows, key=lambda r: r["date"])
        if item.get("source_url") != url or not item.get("valuation_source") or not item.get("valuation_method"):
            errors.append(f"{code} 缺少可核实的估值来源或口径")
            continue
        for field, value in percentiles(item, rows).items():
            if item.get(field) != value:
                errors.append(f"{code} 估值样本或分位不一致：{field}")
    if not errors:
        report = freshness(history, today)
        if report["status"] != "fresh":
            warnings.append("指数估值：" + report["detail"])
        if live.get("valuation_freshness", {}).get("dates_by_index") != report["dates_by_index"]:
            errors.append("live_data.json 中各指数估值日期与估值历史不符")
    if not rules.get("family_risk") or not rules.get("concentration"):
        errors.append("planning_rules.json 缺少 family_risk/concentration")
    if set(preset_items) != {"conservative", "balanced", "aggressive"}:
        errors.append("strategy_presets.json 缺少三套标准方案")
    for preset_id, preset in preset_items.items():
        weights = preset.get("weights", {})
        if set(weights) != codes:
            errors.append(f"{preset_id} 的资产代码与 assets.json 不一致")
        if abs(sum(float(value) for value in weights.values()) - 100.0) > 1e-8:
            errors.append(f"{preset_id} 权重合计不为 100")
        for code in RISK_PREMIUM_OBSERVATION_ASSETS:
            if float(weights.get(code, -1.0)) != 0.0:
                errors.append(f"{preset_id} 不应自动启用观察位 {code}")
    backtest = presets.get("backtest") or {}
    if set((backtest.get("results") or {})) != set(preset_items):
        errors.append("strategy_presets.json 缺少完整回测结果")
    if (backtest.get("quote_alignment_check") or {}).get("status") != "passed":
        errors.append("历史行情与最新行情对齐检查未通过")
    if errors:
        print("\n".join(errors))
        return 1
    if warnings:
        print("数据告警（不阻断）：")
        print("\n".join(f"  ⚠️ {warning}" for warning in warnings))
    print(f"数据校验通过：{len(assets)} 个资产，默认权重 {total_weight:.1f}%，{len(history)} 条估值历史。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
