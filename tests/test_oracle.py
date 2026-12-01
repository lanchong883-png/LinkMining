"""`eval/oracle.py` 的判定逻辑。

这个脚本不在 `src/` 包里（它是评估工具，不是生产代码），所以要按路径加载。
它的 `judge` 有五条分支，每条都对应一个实测踩过的坑：

    dns == 3 优先             `pro.ekiten.jp`：urlscan 14 天前 200，但子域已 NXDOMAIN
    RDAP pending delete       `codeui.co.in`：Wayback 36 天前 200，但域名正在删除
    2xx 和 3xx 都算活         `houstontx.gov`：首页 301，深路径 404
    90 天窗口                 一年前的 200 不能当今天的证据
    ccTLD 没有 RDAP           `.me` `.io` `.pe` 在 IANA bootstrap 里查不到

任何一条改错，评估就会开始误报"系统判错"，而这些误报看起来和真 bug 一模一样。
"""

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("oracle", ROOT / "eval" / "oracle.py")
oracle = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(oracle)


def observation(rdap_state="registered", rdap_detail="", dns=0,
                wayback_status=None, wayback_age=None,
                urlscan_status=None, urlscan_age=None):
    def channel(status, age):
        if status is None:
            return {"state": "none", "detail": "no_capture"}
        return {"state": "ok", "status": status, "age_days": age}

    return {
        "rdap": {"state": rdap_state, "detail": rdap_detail},
        "wayback": channel(wayback_status, wayback_age),
        "urlscan": channel(urlscan_status, urlscan_age),
        "dns_status": dns,
    }


class RegistrableTest(unittest.TestCase):
    def test_plain_domain(self):
        self.assertEqual(oracle.registrable("github.com"), "github.com")

    def test_strips_www(self):
        self.assertEqual(oracle.registrable("www.github.com"), "github.com")

    def test_subdomain_falls_back_to_registered_domain(self):
        self.assertEqual(oracle.registrable("pro.ekiten.jp"), "ekiten.jp")

    def test_second_level_suffix_keeps_three_labels(self):
        self.assertEqual(oracle.registrable("bbc.co.uk"), "bbc.co.uk")
        self.assertEqual(oracle.registrable("datosabiertos.gob.pe"), "datosabiertos.gob.pe")

    def test_platform_subdomain_resolves_to_platform(self):
        # `github.io` 是公共后缀，`foo.github.io` 的注册域是 `github.io`。
        self.assertEqual(oracle.registrable("lonelyplanet.github.io"), "github.io")

    def test_empty_input(self):
        self.assertEqual(oracle.registrable(""), "")
        self.assertEqual(oracle.registrable("localhost"), "")


class RecentlyOkTest(unittest.TestCase):
    def test_recent_200_is_ok(self):
        self.assertTrue(oracle._recently_ok({"state": "ok", "status": "200", "age_days": 3}))

    def test_redirect_counts_as_serving(self):
        # `houstontx.gov` 首页 301 到 www 变体。只认 2xx 会把它判成死的。
        self.assertTrue(oracle._recently_ok({"state": "ok", "status": "301", "age_days": 2}))

    def test_error_status_is_not_ok(self):
        self.assertFalse(oracle._recently_ok({"state": "ok", "status": "404", "age_days": 1}))
        self.assertFalse(oracle._recently_ok({"state": "ok", "status": "410", "age_days": 1}))

    def test_old_capture_is_not_evidence(self):
        self.assertFalse(oracle._recently_ok({"state": "ok", "status": "200", "age_days": 400}))

    def test_failed_channel_is_not_ok(self):
        self.assertFalse(oracle._recently_ok({"state": "error", "detail": "http_429"}))
        self.assertFalse(oracle._recently_ok({"state": "none", "detail": "no_capture"}))

    def test_missing_age_is_not_ok(self):
        self.assertFalse(oracle._recently_ok({"state": "ok", "status": "200", "age_days": None}))


class JudgeTest(unittest.TestCase):
    def test_nxdomain_beats_old_third_party_observation(self):
        # `pro.ekiten.jp`：urlscan 14 天前 200，但三个 DoH 端点一致 NXDOMAIN。
        obs = observation(rdap_state="unknown", dns=3,
                          urlscan_status="200", urlscan_age=14)
        self.assertEqual(oracle.judge(obs), "dead")

    def test_pending_delete_beats_old_wayback_capture(self):
        # `codeui.co.in`：Wayback 36 天前 200，RDAP 说 pending delete + DNS NXDOMAIN。
        obs = observation(rdap_detail="inactive,pending delete,server hold", dns=3,
                          wayback_status="200", wayback_age=36)
        self.assertEqual(oracle.judge(obs), "dead")

    def test_registered_with_recent_observation_is_alive(self):
        obs = observation(wayback_status="200", wayback_age=5)
        self.assertEqual(oracle.judge(obs), "alive")

    def test_registered_without_observation_is_unobserved(self):
        obs = observation(dns=0)
        self.assertEqual(oracle.judge(obs), "unobserved")

    def test_ccTLD_without_rdap_falls_back_to_observation(self):
        obs = observation(rdap_state="unknown", rdap_detail="no_rdap_for_tld",
                          urlscan_status="200", urlscan_age=10)
        self.assertEqual(oracle.judge(obs), "alive")

    def test_rdap_not_found_but_domain_resolves_is_not_dead(self):
        # `clippings.me`：`.me` 没有 RDAP，404 是注册局的缺口，不是域名不存在。
        obs = observation(rdap_state="not_found_but_resolves", dns=0,
                          urlscan_status="200", urlscan_age=1)
        self.assertEqual(oracle.judge(obs), "alive")

    def test_unknown_when_nothing_can_be_verified(self):
        obs = observation(rdap_state="unknown", dns=None)
        self.assertEqual(oracle.judge(obs), "unknown")


class RelationTest(unittest.TestCase):
    def test_system_dead_but_site_alive_is_false_dead(self):
        self.assertEqual(oracle.relation("dead", "alive"), "false_dead")

    def test_blocked_with_live_site_is_not_a_mistake(self):
        self.assertEqual(oracle.relation("blocked", "alive"), "blocked_but_alive")

    def test_alive_but_domain_gone_is_hard_error(self):
        self.assertEqual(oracle.relation("alive", "dead"), "system_alive_domain_gone")

    def test_agreement(self):
        self.assertEqual(oracle.relation("dead", "dead"), "ok")
        self.assertEqual(oracle.relation("alive", "alive"), "ok")

    def test_weak_dead_is_not_counted_as_hard_error(self):
        self.assertEqual(oracle.relation("dead", "unobserved"), "false_dead_weak")
        self.assertNotIn("false_dead_weak", oracle.HARD_ERRORS)


if __name__ == "__main__":
    unittest.main()
