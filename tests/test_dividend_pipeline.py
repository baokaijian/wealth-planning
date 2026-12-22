import json
import os
import sys
import tempfile
import unittest
from datetime import datetime

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import update_data


HTML_510880_JAN21 = """
<html><body>
<table class='w782 comm cfxq'>
<thead><tr><th class='first'>年份</th><th>权益登记日</th><th>除息日</th><th>每10份分红</th><th class='last'>分红发放日</th></tr></thead>
<tbody>
<tr><td>2026年</td><td>2026-01-20</td><td>2026-01-21</td><td>每10份派现金1.4300元</td><td>2026-01-26</td></tr>
</tbody></table>
</body></html>
"""

HTML_510880_JAN21_DUP = """
<html><body>
<table class='w782 comm cfxq'>
<thead><tr><th class='first'>年份</th><th>权益登记日</th><th>除息日</th><th>每10份分红</th><th class='last'>分红发放日</th></tr></thead>
<tbody>
<tr><td>2026年</td><td>2026-01-20</td><td>2026-01-21</td><td>每10份派现金1.4300元</td><td>2026-01-26</td></tr>
<tr><td>2026年</td><td>2026-01-20</td><td>2026-01-21</td><td>每10份派现金1.4300元</td><td>2026-01-26</td></tr>
</tbody></table>
</body></html>
"""

HTML_510880_TWO_EVENTS = """
<html><body>
<table class='w782 comm cfxq'>
<thead><tr><th class='first'>年份</th><th>权益登记日</th><th>除息日</th><th>每10份分红</th><th class='last'>分红发放日</th></tr></thead>
<tbody>
<tr><td>2026年</td><td>2026-07-14</td><td>2026-07-15</td><td>每10份派现金0.5700元</td><td>2026-07-20</td></tr>
<tr><td>2026年</td><td>2026-01-20</td><td>2026-01-21</td><td>每10份派现金1.4300元</td><td>2026-01-26</td></tr>
</tbody></table>
</body></html>
"""

HTML_CONFIRMED_EMPTY = """
<html><body>
<table class='w782 comm cfxq'>
<thead><tr><th class='first'>年份</th><th>权益登记日</th><th>除息日</th><th>每10份分红</th><th class='last'>分红发放日</th></tr></thead>
<tbody><tr><td align='center' colspan='5'>暂无分红信息!</td></tr></tbody>
</table>
</body></html>
"""

HTML_PER_UNIT = """
<html><body>
<table class='w782 comm cfxq'>
<thead><tr><th class='first'>年份</th><th>权益登记日</th><th>除息日</th><th>每份分红</th><th class='last'>分红发放日</th></tr></thead>
<tbody>
<tr><td>2026年</td><td>2026-03-10</td><td>2026-03-11</td><td>每份派现金0.0500元</td><td>2026-03-16</td></tr>
</tbody></table>
</body></html>
"""


def make_quote(code, name, price, price_as_of):
    return {
        code: {
            "name": name,
            "price": price,
            "previous_close": price,
            "open": price,
            "high": price,
            "low": price,
            "price_source": "tencent_realtime_quote",
            "price_as_of": price_as_of,
        }
    }


class DividendPipelineTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.assets_path = os.path.join(self.tmpdir.name, "assets.json")
        self.output_path = os.path.join(self.tmpdir.name, "live_data.json")
        self.sample_assets = [
            {
                "code": "510880",
                "name": "华泰柏瑞红利 ETF",
                "income_type": "dividend",
                "estimated_yield": 4.0,
            },
            {
                "code": "518880",
                "name": "黄金 ETF",
                "income_type": "hedge",
                "estimated_yield": 0.0,
            },
        ]
        with open(self.assets_path, "w", encoding="utf-8") as f:
            json.dump(self.sample_assets, f, ensure_ascii=False, indent=2)

    def tearDown(self):
        self.tmpdir.cleanup()

    def _run_refresh(self, price_510880, price_as_of, dividend_fn, price_518880=9.009):
        def quote_fetcher(_assets):
            q = {}
            q.update(make_quote("510880", "红利ETF华泰柏瑞", price_510880, price_as_of))
            q.update(make_quote("518880", "黄金ETF华安", price_518880, price_as_of))
            return q

        ok = update_data.fetch_live_data(
            assets_path=self.assets_path,
            output_path=self.output_path,
            quote_fetcher=quote_fetcher,
            dividend_fetcher=dividend_fn,
            now=datetime.strptime(price_as_of, "%Y-%m-%d %H:%M:%S"),
        )
        self.assertTrue(ok)
        with open(self.output_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def test_apt_510880_lifecycle_success_timeout_empty_recovery_expiry(self):
        """APT验收：固定日期复现 510880 2026-01-21 每份0.143元事件，依次验证成功->超时->空结果->恢复->过期。"""
        # 1. 成功（2026-09-18，价格 3.339）
        def fetch_stage1(code):
            if code == "510880":
                return update_data.parse_distribution_html(HTML_510880_JAN21)
            return update_data.parse_distribution_html(HTML_CONFIRMED_EMPTY)

        out1 = self._run_refresh(3.339, "2026-09-18 16:15:00", fetch_stage1)
        rec1 = out1["data"]["510880"]
        self.assertEqual(rec1["trailing_12m_cash_per_unit"], 0.143)
        self.assertEqual(rec1["distribution_count"], 1)
        self.assertEqual(rec1["distribution_as_of"], "2026-01-21")
        self.assertEqual(rec1["distribution_months"], {"1": 1.0})
        self.assertEqual(rec1["yield"], round(0.143 / 3.339 * 100, 4))
        self.assertEqual(rec1["impliedYield"], rec1["yield"])
        self.assertEqual(rec1["yield_method"], "trailing_12m_cash_distributions")
        self.assertEqual(rec1["distribution_coverage"], "complete")
        self.assertFalse(rec1["distribution_coverage_incomplete"])
        self.assertEqual(rec1["distribution_fetch_status"], "verified")
        self.assertEqual(
            out1["verified_distributions"]["510880"],
            [
                {
                    "ex_date": "2026-01-21",
                    "cash_per_unit": 0.143,
                    "source": "eastmoney_fhsp",
                    "registration_date": "2026-01-20",
                }
            ],
        )
        # 518880 确认无分红，不应误标覆盖不完整
        gold1 = out1["data"]["518880"]
        self.assertEqual(gold1["distribution_fetch_status"], "confirmed_empty")
        self.assertFalse(gold1["distribution_coverage_incomplete"])
        self.assertEqual(out1["data_quality"]["fetch_error_count"], 0)
        self.assertEqual(out1["data_quality"]["incomplete_coverage_count"], 0)

        # 2. 超时（2026-09-19，价格变为 3.575）
        def fetch_stage2(code):
            if code == "510880":
                return update_data.fetch_distribution_events(
                    code,
                    text_fetcher=lambda _url: (_ for _ in ()).throw(TimeoutError("timed out")),
                )
            return update_data.parse_distribution_html(HTML_CONFIRMED_EMPTY)

        out2 = self._run_refresh(3.575, "2026-09-19 16:15:00", fetch_stage2)
        rec2 = out2["data"]["510880"]
        self.assertEqual(rec2["trailing_12m_cash_per_unit"], 0.143)
        self.assertEqual(rec2["distribution_count"], 1)
        self.assertEqual(rec2["distribution_as_of"], "2026-01-21")
        self.assertEqual(rec2["distribution_months"], {"1": 1.0})
        self.assertEqual(rec2["yield"], round(0.143 / 3.575 * 100, 4))
        self.assertEqual(rec2["yield"], 4.0)
        self.assertEqual(rec2["distribution_coverage"], "incomplete")
        self.assertTrue(rec2["distribution_coverage_incomplete"])
        self.assertEqual(rec2["distribution_fetch_status"], "fetch_failed")
        self.assertEqual(len(out2["verified_distributions"]["510880"]), 1)
        self.assertEqual(out2["data_quality"]["fetch_error_count"], 1)
        self.assertEqual(out2["data_quality"]["incomplete_coverage_count"], 1)
        self.assertEqual(out2["data_quality"]["alerts"][0]["reason"], "dividend_source_fetch_failed")

        # 3a. 无法确认的空结果：空响应体（2026-09-20，价格变为 2.860）
        def fetch_stage3_blank(code):
            if code == "510880":
                return update_data.fetch_distribution_events(code, text_fetcher=lambda _url: "")
            return update_data.parse_distribution_html(HTML_CONFIRMED_EMPTY)

        out3a = self._run_refresh(2.860, "2026-09-20 16:15:00", fetch_stage3_blank)
        rec3a = out3a["data"]["510880"]
        self.assertEqual(rec3a["trailing_12m_cash_per_unit"], 0.143)
        self.assertEqual(rec3a["distribution_count"], 1)
        self.assertEqual(rec3a["distribution_as_of"], "2026-01-21")
        self.assertEqual(rec3a["distribution_months"], {"1": 1.0})
        self.assertEqual(rec3a["yield"], round(0.143 / 2.860 * 100, 4))
        self.assertEqual(rec3a["yield"], 5.0)
        self.assertEqual(rec3a["distribution_coverage"], "incomplete")
        self.assertTrue(rec3a["distribution_coverage_incomplete"])
        self.assertEqual(rec3a["distribution_fetch_status"], "unconfirmed_empty")
        self.assertEqual(out3a["data_quality"]["alerts"][0]["reason"], "dividend_source_unconfirmed_empty")

        # 3b. 无法确认的空结果：既有历史已验证事件，上游异常返回“暂无分红信息!”（价格 3.250）
        def fetch_stage3_contradictory_empty(code):
            return update_data.parse_distribution_html(HTML_CONFIRMED_EMPTY)

        out3b = self._run_refresh(3.250, "2026-09-20 16:20:00", fetch_stage3_contradictory_empty)
        rec3b = out3b["data"]["510880"]
        self.assertEqual(rec3b["trailing_12m_cash_per_unit"], 0.143)
        self.assertEqual(rec3b["distribution_months"], {"1": 1.0})
        self.assertEqual(rec3b["yield"], round(0.143 / 3.250 * 100, 4))
        self.assertTrue(rec3b["distribution_coverage_incomplete"])
        self.assertEqual(rec3b["distribution_fetch_status"], "unconfirmed_empty")

        # 4. 恢复（2026-09-21，价格变为 3.100，返回含重复行的 HTML 验证去重）
        def fetch_stage4_recovery(code):
            if code == "510880":
                return update_data.parse_distribution_html(HTML_510880_JAN21_DUP)
            return update_data.parse_distribution_html(HTML_CONFIRMED_EMPTY)

        out4 = self._run_refresh(3.100, "2026-09-21 16:15:00", fetch_stage4_recovery)
        rec4 = out4["data"]["510880"]
        self.assertEqual(len(out4["verified_distributions"]["510880"]), 1)
        self.assertEqual(rec4["trailing_12m_cash_per_unit"], 0.143)
        self.assertEqual(rec4["distribution_count"], 1)
        self.assertEqual(rec4["distribution_as_of"], "2026-01-21")
        self.assertEqual(rec4["distribution_months"], {"1": 1.0})
        self.assertEqual(rec4["yield"], round(0.143 / 3.100 * 100, 4))
        self.assertEqual(rec4["distribution_coverage"], "complete")
        self.assertFalse(rec4["distribution_coverage_incomplete"])
        self.assertEqual(rec4["distribution_fetch_status"], "verified")
        self.assertEqual(out4["data_quality"]["fetch_error_count"], 0)
        self.assertEqual(out4["data_quality"]["incomplete_coverage_count"], 0)

        # 5a. 过期前最后一天（第365天：2027-01-20，价格 3.200）仍在365天窗口内
        out5a = self._run_refresh(3.200, "2027-01-20 16:15:00", fetch_stage1)
        rec5a = out5a["data"]["510880"]
        self.assertEqual(rec5a["trailing_12m_cash_per_unit"], 0.143)
        self.assertEqual(rec5a["distribution_count"], 1)
        self.assertEqual(rec5a["distribution_months"], {"1": 1.0})
        self.assertEqual(rec5a["yield"], round(0.143 / 3.200 * 100, 4))

        # 5b. 过期（第366天：2027-01-21，价格 3.250）正常恢复抓取仅含2026-01-21时自动过期
        out5b = self._run_refresh(3.250, "2027-01-21 16:15:00", fetch_stage1)
        rec5b = out5b["data"]["510880"]
        self.assertEqual(rec5b["trailing_12m_cash_per_unit"], 0.0)
        self.assertEqual(rec5b["distribution_count"], 0)
        self.assertEqual(rec5b["distribution_as_of"], "")
        self.assertEqual(rec5b["distribution_months"], {})
        self.assertIsNone(rec5b["yield"])
        self.assertIsNone(rec5b["impliedYield"])
        self.assertEqual(rec5b["yield_method"], "no_cash_distribution_in_trailing_12m")
        self.assertEqual(rec5b["trailing_12m_distributions"], [])
        self.assertFalse(rec5b["distribution_coverage_incomplete"])

        # 5c. 过期且同时发生超时（2027-01-22）：已过期的历史分红也绝不被当成未来承诺继续计入
        out5c = self._run_refresh(3.300, "2027-01-22 16:15:00", fetch_stage2)
        rec5c = out5c["data"]["510880"]
        self.assertEqual(rec5c["trailing_12m_cash_per_unit"], 0.0)
        self.assertEqual(rec5c["distribution_count"], 0)
        self.assertEqual(rec5c["distribution_months"], {})
        self.assertIsNone(rec5c["yield"])
        self.assertTrue(rec5c["distribution_coverage_incomplete"])
        self.assertEqual(rec5c["distribution_fetch_status"], "fetch_failed")

    def test_item_by_item_expiry_and_price_recalculation(self):
        """验证多笔分红逐条过期，旧事件过期后仅保留窗口内未过期事件并按最新价格重算。"""
        def fetch_two(code):
            if code == "510880":
                return update_data.parse_distribution_html(HTML_510880_TWO_EVENTS)
            return update_data.parse_distribution_html(HTML_CONFIRMED_EMPTY)

        out_both = self._run_refresh(4.000, "2026-09-21 16:15:00", fetch_two)
        rec_both = out_both["data"]["510880"]
        self.assertEqual(rec_both["trailing_12m_cash_per_unit"], 0.2)
        self.assertEqual(rec_both["distribution_count"], 2)
        self.assertEqual(rec_both["distribution_months"], {"1": 0.715, "7": 0.285})
        self.assertEqual(rec_both["yield"], round(0.2 / 4.000 * 100, 4))

        # 2027-01-21 且发生超时：2026-01-21 过期，2026-07-15 仍在365天窗口内，按最新价格 3.000 重算
        def fetch_timeout(code):
            if code == "510880":
                return update_data.fetch_distribution_events(
                    code,
                    text_fetcher=lambda _url: (_ for _ in ()).throw(TimeoutError("read timed out")),
                )
            return update_data.parse_distribution_html(HTML_CONFIRMED_EMPTY)

        out_partial = self._run_refresh(3.000, "2027-01-21 16:15:00", fetch_timeout)
        rec_partial = out_partial["data"]["510880"]
        self.assertEqual(rec_partial["trailing_12m_cash_per_unit"], 0.057)
        self.assertEqual(rec_partial["distribution_count"], 1)
        self.assertEqual(rec_partial["distribution_as_of"], "2026-07-15")
        self.assertEqual(rec_partial["distribution_months"], {"7": 1.0})
        self.assertEqual(rec_partial["yield"], round(0.057 / 3.000 * 100, 4))
        self.assertTrue(rec_partial["distribution_coverage_incomplete"])
        self.assertEqual(len(rec_partial["trailing_12m_distributions"]), 1)
        self.assertEqual(rec_partial["trailing_12m_distributions"][0]["ex_date"], "2026-07-15")

    def test_never_reverse_engineer_details_from_legacy_summary(self):
        """验证严禁由旧汇总值（trailing_12m_cash_per_unit/yield/distribution_months）反推分红明细。"""
        legacy_payload = {
            "status": "success",
            "timestamp": "2026-09-18 16:15:00",
            "data": {
                "510880": {
                    "name": "红利ETF华泰柏瑞",
                    "price": 3.339,
                    "price_as_of": "2026-09-18 16:14:38",
                    "yield": 4.2827,
                    "impliedYield": 4.2827,
                    "yield_method": "trailing_12m_cash_distributions",
                    "trailing_12m_cash_per_unit": 0.143,
                    "distribution_count": 1,
                    "distribution_as_of": "2026-01-21",
                    "distribution_months": {"1": 1.0},
                }
            },
        }
        with open(self.output_path, "w", encoding="utf-8") as f:
            json.dump(legacy_payload, f, ensure_ascii=False, indent=2)

        loaded = update_data.load_persisted_distribution_events(self.output_path)
        self.assertEqual(loaded, {})

        def fetch_timeout(code):
            if code == "510880":
                return update_data.fetch_distribution_events(
                    code,
                    text_fetcher=lambda _url: (_ for _ in ()).throw(TimeoutError("timeout")),
                )
            return update_data.parse_distribution_html(HTML_CONFIRMED_EMPTY)

        out = self._run_refresh(3.500, "2026-09-19 16:15:00", fetch_timeout)
        rec = out["data"]["510880"]
        self.assertEqual(out["verified_distributions"]["510880"], [])
        self.assertEqual(rec["trailing_12m_cash_per_unit"], 0.0)
        self.assertEqual(rec["distribution_count"], 0)
        self.assertEqual(rec["distribution_months"], {})
        self.assertIsNone(rec["yield"])
        self.assertTrue(rec["distribution_coverage_incomplete"])

    def test_parse_per_unit_and_unconfirmed_html_variants(self):
        parsed = update_data.parse_distribution_html(HTML_PER_UNIT)
        self.assertEqual(parsed["status"], "verified")
        self.assertEqual(parsed["events"][0]["cash_per_unit"], 0.05)
        self.assertEqual(parsed["events"][0]["ex_date"], "2026-03-11")
        self.assertEqual(parsed["events"][0]["source"], "eastmoney_fhsp")

        # 页面含派现金文案但结构变更时必须报错而非静默空
        changed = update_data.parse_distribution_html("<div>2026-01-21 每10份派现金1.4300元</div>")
        self.assertEqual(changed["status"], "fetch_failed")
        self.assertFalse(changed["confirmed"])
        self.assertIn("页面结构已变化", changed["error"])

        # 缺表 / 反爬 / 空 tbody 都必须是 unconfirmed_empty
        for bad_html in [
            "",
            "   ",
            "<html><body>Access Denied</body></html>",
            "<table class='w782 comm cfxq'><thead><tr><th>除息日</th></tr></thead><tbody></tbody></table>",
            "<table class='w782 comm cfxq'><thead><tr><th>除息日</th></tr></thead><tbody><tr><td>2026年</td><td>格式变更</td></tr></tbody></table>",
        ]:
            res = update_data.parse_distribution_html(bad_html)
            self.assertEqual(res["status"], "unconfirmed_empty", f"failed for {bad_html!r}")
            self.assertFalse(res["confirmed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
