"""评估工具链的纯逻辑：抽样配额、判对口径、置信区间、dead 回看分类。

这三个脚本（`sample.py` / `report.py` / `dead_watch.py`）替代了原来"人工标注"的
整条待办，所以它们自己的判断不能出错——错一次就是一批假的"系统判错了"。

每个用例对应一个会静默出错的点：

    blocked 判对口径      只认 ok 会把 blocked 全部算错
    Wilson 边界           n=0 / k=0 / k=n 时正态近似会给出越界区间
    parked 全取           稀有类被配额截断，该类就永远没有读数
    dead 回看分类         不区分"误杀"和"域名重新注册"，会算出一个虚高的误杀率
"""

import importlib.util
import sqlite3
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "eval" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


report = _load("report")
dead_watch = _load("dead_watch")
sample = _load("sample")


class CorrectnessTest(unittest.TestCase):
    """判对口径。"""

    def test_blocked_counts_as_correct_when_site_is_alive(self):
        # 站活着、我们读不到 —— 判 blocked 就是对的。这是 blocked 唯一的正面证据。
        self.assertTrue(report.is_correct("blocked", "blocked_but_alive"))

    def test_blocked_ok_also_counts(self):
        self.assertTrue(report.is_correct("blocked", "ok"))

    def test_blocked_transient_relation_does_not_count(self):
        # 站活着但我们没应答：该判 blocked 却判了 transient，不算对。
        self.assertFalse(report.is_correct("blocked", "transient_but_alive"))

    def test_transient_alive_is_not_counted_as_correct(self):
        # transient 是待观察态。站活着说明这次没读到，不判对也不判错，
        # 但绝不能算进"判对"，否则 transient 的准确率会虚高。
        self.assertFalse(report.is_correct("transient", "transient_but_alive"))

    def test_dead_only_accepts_ok(self):
        self.assertTrue(report.is_correct("dead", "ok"))
        self.assertFalse(report.is_correct("dead", "false_dead"))
        self.assertFalse(report.is_correct("dead", "false_dead_weak"))

    def test_parked_counts_only_when_ns_points_to_parker(self):
        # oracle 现在用 DNS 的 NS 记录判停放。只有 NS 指向停放商（ok）算验证通过；
        # 「站点挂起 / 默认页」那类域名活着、NS 干净，落在 parked_but_alive，
        # 是口径差异不是错判，不能混进准确率。
        self.assertTrue(report.is_correct("parked", "ok"))
        self.assertFalse(report.is_correct("parked", "parked_but_alive"))

    def test_unknown_verdict_is_never_correct(self):
        self.assertFalse(report.is_correct("", "ok"))


class WilsonTest(unittest.TestCase):
    """置信区间。"""

    def test_empty_sample_returns_zero(self):
        self.assertEqual(report.wilson(0, 0), (0.0, 0.0))

    def test_zero_hits_has_positive_upper_bound(self):
        # 0/100 不等于"准确率一定是 0"。正态近似在这里会给出 [0, 0]。
        low, high = report.wilson(0, 100)
        self.assertEqual(low, 0.0)
        self.assertGreater(high, 0.03)
        self.assertLess(high, 0.05)

    def test_all_hits_has_lower_bound_below_one(self):
        low, high = report.wilson(100, 100)
        self.assertLess(low, 1.0)
        self.assertGreater(low, 0.95)
        # 上界数学上是 1，浮点算出来是 1 - 1e-16，按容差比。
        self.assertAlmostEqual(high, 1.0, places=9)

    def test_interval_contains_point_estimate(self):
        for k, n in ((10, 20), (90, 100), (1, 50), (49, 50)):
            low, high = report.wilson(k, n)
            self.assertLessEqual(low, k / n)
            self.assertGreaterEqual(high, k / n)

    def test_interval_stays_inside_unit_range(self):
        for k, n in ((0, 3), (3, 3), (1, 1000)):
            low, high = report.wilson(k, n)
            self.assertGreaterEqual(low, 0.0)
            self.assertLessEqual(high, 1.0)

    def test_more_samples_narrower_interval(self):
        _, high_small = report.wilson(90, 100)
        low_small, _ = report.wilson(90, 100)
        _, high_big = report.wilson(900, 1000)
        low_big, _ = report.wilson(900, 1000)
        self.assertLess(high_big - low_big, high_small - low_small)


class DeadRecheckTest(unittest.TestCase):
    """dead 隔月回看的分类。"""

    def test_alive_with_old_registration_is_false_dead(self):
        verdict, _ = dead_watch.classify("2026-12-01", "alive", "2015-03-04")
        self.assertEqual(verdict, "false_dead")

    def test_alive_with_new_registration_is_not_our_fault(self):
        # 域名在判定之后被重新注册，换了主人。判死是对的。
        verdict, _ = dead_watch.classify("2026-12-01", "alive", "2026-12-20")
        self.assertEqual(verdict, "re_registered")

    def test_registration_on_the_same_day_counts_as_reregistered(self):
        verdict, _ = dead_watch.classify("2026-12-01", "alive", "2026-12-01")
        self.assertEqual(verdict, "re_registered")

    def test_missing_registration_date_falls_back_to_false_dead(self):
        # 没有注册时间时不能默认"不是我们的错"——宁可暴露问题。
        verdict, _ = dead_watch.classify("2026-12-01", "alive", "")
        self.assertEqual(verdict, "false_dead")

    def test_still_dead_is_confirmed(self):
        verdict, _ = dead_watch.classify("2026-12-01", "dead", "")
        self.assertEqual(verdict, "confirmed_dead")

    def test_unobserved_is_not_a_verdict(self):
        verdict, _ = dead_watch.classify("2026-12-01", "unobserved", "2010-01-01")
        self.assertEqual(verdict, "still_unobserved")

    def test_unknown_state_does_not_invent_an_answer(self):
        verdict, _ = dead_watch.classify("2026-12-01", "unknown", "")
        self.assertEqual(verdict, "unknown")


class SampleQuotaTest(unittest.TestCase):
    """抽样配额。"""

    def _db(self, rows):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE resources (id TEXT, hostname TEXT, website_url TEXT,"
                    " site_verdict TEXT, site_reason TEXT, merged_into TEXT)")
        con.executemany("INSERT INTO resources VALUES (?,?,?,?,?,?)", rows)
        con.commit()
        return con

    def _rows(self, verdict, count, merged=False):
        return [(f"{verdict}-{i}", f"{verdict}{i}.example", f"https://{verdict}{i}.example/",
                 verdict, "", "parent" if merged else None) for i in range(count)]

    def test_parked_is_taken_whole_even_below_quota(self):
        # parked 全库只有 11 条，配额 3 不能把它截成 3 条。
        con = self._db(self._rows("parked", 5))
        pool = sample.load(con, "parked")
        self.assertEqual(len(pool), 5)

    def test_merged_rows_are_excluded(self):
        # 归并掉的资源不是独立域名，抽进来会重复计同一个站。
        con = self._db(self._rows("alive", 4) + self._rows("alive", 2, merged=True))
        pool = sample.load(con, "alive")
        self.assertEqual(len(pool), 4)

    def test_empty_verdict_is_empty_not_error(self):
        con = self._db(self._rows("alive", 2))
        self.assertEqual(sample.load(con, "dead"), [])

    def test_verdicts_cover_all_five_classes(self):
        self.assertEqual(set(sample.VERDICTS),
                         {"alive", "blocked", "transient", "dead", "parked"})


class ReportRunsTest(unittest.TestCase):
    """整份报告要能从头跑到尾。

    只测纯函数漏过一类错误：报告末尾的汇总段落没有测试覆盖，`defaultdict` 被当成
    `Counter` 用（`.most_common()` 不存在）——前面的表全打出来了，最后一步崩。
    这种崩法最糟：数字已经刷屏，人以为看完了。
    """

    FIELDS = ["hostname", "site_verdict", "site_reason", "label", "oracle_state", "relation"]

    def run_report(self, rows, *extra):
        import contextlib
        import io
        import sys
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False,
                                         encoding="utf-8", newline="") as handle:
            writer = __import__("csv").writer(handle)
            writer.writerow(self.FIELDS)
            writer.writerows(rows)
            path = handle.name
        argv = sys.argv
        sys.argv = ["report.py", "--input", path, *extra]
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                report.main()
        finally:
            sys.argv = argv
        return buffer.getvalue()

    def test_hard_errors_section_prints(self):
        # 一条 false_dead，走「按系统判定原因」那段汇总——崩的就是这里。
        out = self.run_report([
            ["a.example", "dead", "http_404", "", "alive", "false_dead"],
            ["b.example", "alive", "ok", "", "alive", "ok"],
        ])
        self.assertIn("硬错判 1 条", out)
        self.assertIn("按系统判定原因", out)
        self.assertIn("口径差异", out)

    def test_no_hard_errors_still_finishes(self):
        out = self.run_report([["b.example", "alive", "ok", "", "alive", "ok"]])
        self.assertIn("硬错判 0 条", out)
        self.assertIn("95%", out)


if __name__ == "__main__":
    unittest.main()
