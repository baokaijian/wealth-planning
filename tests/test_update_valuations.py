import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import update_valuations as valuations


TODAY = date(2026, 12, 13)
DAY = "2026-12-11"
URL = valuations.URLS["000300"]
PAGE = f"""
<link rel="canonical" href="{URL}"/>
<meta name="description" content="{DAY}，沪深300的最新加权平均市盈率：12.58，加权平均市净率：1.31，加权平均股息率：3.03，中位数市盈率：17.95。">
<span>数据更新时间</span><span>{DAY}</span>
""".encode()


class ValuationTests(unittest.TestCase):
    def setUp(self):
        self.row = valuations.parse("000300", PAGE)

    def test_cn_requires_code_name_date_and_weighted_values(self):
        self.assertEqual((self.row["date"], self.row["pe"], self.row["pb"], self.row["dividend_yield"]),
                         (DAY, 12.58, 1.31, 3.03))
        for before, after in [("000300.SH", "000905.SH"), ("沪深300", "中证500"),
                              ("加权平均市净率", "等权市净率"), ("12.58", "--"),
                              (DAY + "</span>", "2026-12-10</span>")]:
            with self.subTest(before=before), self.assertRaises(ValueError):
                valuations.parse("000300", PAGE.replace(before.encode(), after.encode()))

    def test_hk_card_uses_exact_symbol_and_skips_medians(self):
        page = """
        <a class="hk-card" href="/stockdata/hk-index-valuation?indexCode=hsi">恒生指数 hsi 更新至 2026-12-10</a>
        <a class="hk-card" href="/stockdata/hk-index-valuation?indexCode=hstech">
        恒生科技指数 hstech 更新至 2026-12-11 市盈率TTM 16.81 中位 13.2 市净率PB 1.75 中位 2.12 股息率TTM 1.29% 中位 0%</a>
        """.encode()
        row = valuations.parse("HKTECH", page)
        self.assertEqual((row["date"], row["pe"], row["pb"], row["dividend_yield"]), (DAY, 16.81, 1.75, 1.29))
        with self.assertRaises(ValueError):
            valuations.parse("HSHYLV", page)

    def test_us_uses_own_date_and_does_not_import_one_year_rank(self):
        # 锚定区域外故意放同名标签的诱饵数值，解析不得误取。
        page = """Price/Earnings (TTM) 99.99 88.88 Price/Book (TTM) 9.99 8.88 Yield (TTM) 9.99% 8.88%
        Fund Information Fund information Name State Street SPDR S&P 500 ETF (SPY)
        Invesco QQQ Trust (QQQ) Asset Class U.S. Equity U.S. Equity
        Price/Earnings (TTM) 22.25 30.10 Price/Book (TTM) 4.98 8.20
        Yield (SEC) 1.10% 0.80% Yield (TTM) 1.19% 0.85% Assets 700.00 B 400.00 B
        Performance Summary
        Weight Yield Expense Ratio P/E Contribution SEC TTM Net Gross Return Risk
        SPY State Street SPDR S&P 500 ETF Large Blend 100.00% 1.10% 1.19% 0.09% 0.09% 22.25 $28,969 100.00%
        Weight Yield Expense Ratio P/E Contribution SEC TTM Net Gross Return Risk
        QQQ Invesco QQQ Trust Large Growth 100.00% 0.80% 0.85% 0.18% 0.18% 30.10 $50,022 100.00%
        Fund fundamentals data as of 12/10/2026""".encode()
        row = valuations.parse("SPX", page)
        self.assertEqual((row["date"], row["pe"], row["pb"], row["dividend_yield"]),
                         ("2026-12-10", 22.25, 4.98, 1.19))
        self.assertNotIn("pe_percentile_3y", row)
        ndx = valuations.parse("NDX", page)
        self.assertEqual((ndx["pe"], ndx["pb"], ndx["dividend_yield"]), (30.10, 8.20, 0.85))
        swapped = page.replace(
            b"Name State Street SPDR S&P 500 ETF (SPY)\n        Invesco QQQ Trust (QQQ)",
            b"Name Invesco QQQ Trust (QQQ) State Street SPDR S&P 500 ETF (SPY)")
        with self.assertRaises(ValueError):
            valuations.parse("SPX", swapped)
        # 两处 P/E 不一致或数值超界时拒绝写入。
        with self.assertRaises(ValueError):
            valuations.parse("SPX", page.replace(b"22.25 $28,969", b"26.87 $28,969"))
        with self.assertRaises(ValueError):
            valuations.parse("SPX", page.replace(b"Price/Earnings (TTM) 22.25",
                                                 b"Price/Earnings (TTM) 99.99")
                             .replace(b"0.09% 22.25 $", b"0.09% 99.99 $"))
        # 相对上一条记录跳变超过 15% 时拒绝写入（2026-12-30 Actions 偏移组数值形态）。
        prior = {**row, "date": "2026-12-08", "pe": 21.74, "pb": 4.88}
        with self.assertRaises(ValueError):
            valuations.prepare({**row, "pe": 26.87, "pb": 5.67}, [prior], TODAY)

    def test_csi_uses_factsheet_date_not_launch_or_fetch_date(self):
        text = """2026年11月30日
        全称 中证国新央企股东回报指数 指数代码 932039
        发布日期 2022年11月16日 滚动市盈率 12.87
        3年年化 16.99% 市净率 1.15
        股息率 3.57% 指数指标均采用个股“计算用股本”计算得出"""
        self.assertEqual(valuations.parse_csi(text), ("2026-11-30", "12.87", "1.15", "3.57"))
        with self.assertRaises(ValueError):
            valuations.parse_csi(text.replace("932039", "000300"))

    def test_no_invalid_future_old_or_conflicting_observation(self):
        changes = [{"pe": v} for v in (None, False, "9", 0, -1, float("inf"), float("nan"))]
        changes += [{"pb": 0}, {"dividend_yield": -1}, {"dividend_yield": 101},
                    {"date": "2026-12-14"}, {"date": "2026-12-12"}, {"date": "2026-11-20"}]
        for fields in changes:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                valuations.prepare({**self.row, **fields}, [], TODAY)
        for fields in ({"date": "2026-12-10"}, {"pe": 11}):
            with self.assertRaises(ValueError):
                valuations.prepare({**self.row, **fields}, [self.row], TODAY)
        self.assertIsNone(valuations.prepare(self.row, [self.row], TODAY))
        zero = valuations.prepare({**self.row, "dividend_yield": 0}, [], TODAY)
        self.assertEqual(zero["dividend_yield"], 0)

    def test_rank_only_uses_prior_comparable_dates_in_window(self):
        day = date.fromisoformat(DAY)
        prior = [{**self.row, "date": (day - timedelta(weeks=i)).isoformat(), "pe": 10 if i <= 20 else 15}
                 for i in range(1, 54)]
        other = [{**prior[0], "source_url": None}, {**prior[1], "valuation_method": "other"},
                 {**self.row, "date": "2023-01-03"}, self.row]
        result = valuations.percentiles(self.row, prior + other)
        self.assertEqual(result["percentile_observation_count"], 53)
        self.assertEqual(result["pe_percentile_3y"], round(2000 / 53, 2))
        self.assertEqual(result["percentile_window"], "3y")
        sparse = valuations.percentiles(self.row, prior[:5] + other)
        self.assertEqual(sparse["percentile_window"], "insufficient_history_neutral")
        self.assertTrue(all(sparse[key + "_percentile_3y"] == 50 for key in valuations.METRICS))

    def test_one_recent_index_cannot_mask_old_or_missing_indices(self):
        rows = [{"index_code": code, "date": DAY} for code in valuations.URLS]
        self.assertEqual(valuations.freshness(rows, TODAY)["status"], "fresh")
        rows[0]["date"] = "2026-11-30"
        self.assertEqual(valuations.freshness(rows, TODAY)["status"], "aging")
        rows[0]["date"] = "2026-07-20"
        report = valuations.freshness(rows, TODAY)
        self.assertEqual(report["status"], "stale")
        self.assertIn(rows[0]["index_code"], report["detail"])
        with self.assertRaises(ValueError):
            valuations.freshness(rows[1:], TODAY)

    def test_partial_outage_updates_only_successful_index(self):
        urls = {code: valuations.URLS[code] for code in ("000300", "000905")}
        with tempfile.TemporaryDirectory() as folder, patch.dict(valuations.URLS, urls, clear=True):
            path = Path(folder) / "history.json"
            prior = [{**self.row, "index_code": code, "source_url": url, "date": "2026-10-08"}
                     for code, url in urls.items()]
            path.write_text(json.dumps(prior), encoding="utf-8")
            # Wrong index served for 000905 must never refresh its date.
            self.assertEqual(valuations.refresh(path, lambda _: PAGE, TODAY, 1), ["000905"])
            rows = json.loads(path.read_bytes())
            self.assertEqual(rows[:-1], prior)
            self.assertEqual(rows[-1]["index_code"], "000300")
            self.assertEqual(valuations.freshness(rows, TODAY)["status"], "stale")

    @patch("update_valuations.time.sleep")
    def test_retry_and_replay_preserve_original_rows_and_fail_closed(self, sleep):
        with tempfile.TemporaryDirectory() as folder, patch.dict(valuations.URLS, {"000300": URL}, clear=True):
            path = Path(folder) / "history.json"
            prior = {**self.row, "date": "2026-10-08"}
            path.write_text(json.dumps([prior]), encoding="utf-8")
            fetch = Mock(side_effect=[TimeoutError(), PAGE])
            self.assertEqual(valuations.refresh(path, fetch, TODAY), [])
            self.assertEqual(fetch.call_count, 2)
            rows = json.loads(path.read_bytes())
            self.assertEqual(rows[0], prior)
            self.assertEqual(len(rows), 2)
            before = path.read_bytes()
            self.assertEqual(valuations.refresh(path, lambda url: PAGE, TODAY), [])
            self.assertEqual(valuations.refresh(path, lambda url: b"bad response", TODAY, 1), ["000300"])
            self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
