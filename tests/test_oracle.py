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
                urlscan_status=None, urlscan_age=None,
                crawl_status=None, crawl_age=None,
                parking="none", nameservers=None):
    def channel(status, age):
        if status is None:
            return {"state": "none", "detail": "no_capture"}
        return {"state": "ok", "status": status, "age_days": age}

    return {
        "rdap": {"state": rdap_state, "detail": rdap_detail},
        "wayback": channel(wayback_status, wayback_age),
        "urlscan": channel(urlscan_status, urlscan_age),
        "crawl": channel(crawl_status, crawl_age),
        "parking_ns": {"state": parking, "detail": "",
                       "nameservers": nameservers or []},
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


class ParkingMarkerTest(unittest.TestCase):
    """NS 匹配。这条表加错一项，就会把一片正常站判成停放。"""

    def test_park_my_domain(self):
        # `blague.xyz` 实测：ns1/ns2.park-my-domain.net
        self.assertEqual(oracle._parking_marker(["ns1.park-my-domain.net"]),
                         "park-my-domain")

    def test_spaceship_launch_nameservers(self):
        # `orbic.ai` / `gingeroil.com` 实测：launch1/launch2.spaceship.net
        self.assertEqual(oracle._parking_marker(["launch2.spaceship.net"]),
                         "launch2.spaceship")

    def test_godaddy_domaincontrol_is_not_parking(self):
        # 关键：GoDaddy 的正常托管站也用 domaincontrol.com。
        # 把 domaincontrol 加进表会把一片活站判成停放，这是最容易犯的错。
        self.assertEqual(oracle._parking_marker(["ns35.domaincontrol.com"]), "")

    def test_cloudflare_is_not_parking(self):
        # `shellstorm.org` 实测：系统判 parked，但 NS 是 cloudflare，
        # 说明它是 `server_placeholder`（默认页），不是域名停放。
        self.assertEqual(oracle._parking_marker(["giancarlo.ns.cloudflare.com"]), "")

    def test_empty_list(self):
        self.assertEqual(oracle._parking_marker([]), "")


class ParkingVerdictTest(unittest.TestCase):
    """停放判定在 judge 里的优先级。"""

    def test_ns_pointing_to_parker_is_parked(self):
        self.assertEqual(oracle.judge(observation(parking="parking")), "parked")

    def test_pending_delete_beats_parking(self):
        # 域名正在被删除，比"还在停放、也许卖得出去"更确定。
        obs = observation(rdap_detail="pending delete,redemption period", parking="parking")
        self.assertEqual(oracle.judge(obs), "dead")

    def test_nxdomain_beats_parking(self):
        # DNS 都 NXDOMAIN 了，NS 不可能还指向停放商；真出现了也以 NXDOMAIN 为准。
        self.assertEqual(oracle.judge(observation(dns=3, parking="parking")), "dead")

    def test_clean_nameservers_fall_through_to_alive(self):
        obs = observation(parking="none", wayback_status="200", wayback_age=5)
        self.assertEqual(oracle.judge(obs), "alive")


class ParkingRelationTest(unittest.TestCase):
    """停放两个方向的错判要分开记。"""

    def test_agreement_is_ok(self):
        self.assertEqual(oracle.relation("parked", "parked"), "ok")

    def test_system_alive_but_ns_says_parking(self):
        # NS 指向停放商，系统却判 alive —— 漏判停放。
        self.assertEqual(oracle.relation("alive", "parked"), "system_missed_parking")

    def test_system_parked_but_nameservers_clean(self):
        # 系统判停放，但 NS 没指向停放商（站点挂起 / 默认页）。
        self.assertEqual(oracle.relation("parked", "alive"), "parked_but_alive")

    def test_blocked_with_parking_ns_is_not_hard_error(self):
        self.assertEqual(oracle.relation("blocked", "parked"), "parked_but_alive")
        self.assertNotIn("parked_but_alive", oracle.HARD_ERRORS)


class CrawlChannelTest(unittest.TestCase):
    """Common Crawl 补 Wayback 的短板。"""

    def test_recent_200_counts_as_alive(self):
        # `seriouspony.com` 实测：Wayback 90 天内没记录，CC 有 11 月的 200。
        self.assertEqual(oracle.judge(observation(crawl_status="200", crawl_age=20)), "alive")

    def test_redirect_counts_as_serving(self):
        # `orbic.ai` 实测：CC 记录是 301。
        self.assertEqual(oracle.judge(observation(crawl_status="301", crawl_age=10)), "alive")

    def test_old_record_does_not_count(self):
        # 窗口外的记录是历史，不能当现在。
        self.assertEqual(oracle.judge(observation(crawl_status="200", crawl_age=200)),
                         "unobserved")

    def test_crawl_alone_can_raise_coverage(self):
        # 没有任何 Wayback / urlscan 记录时，CC 单独就能给出结论——
        # 这正是覆盖率提升的来源。
        obs = observation(crawl_status="200", crawl_age=15)
        self.assertNotEqual(oracle.judge(obs), "unobserved")


class PendingDeleteTest(unittest.TestCase):
    """RDAP 说域名在删除中，还要看它现在能不能用。"""

    def test_pending_delete_with_nxdomain_is_dead(self):
        # `codeui.co.in` 实测：pending delete + inactive + server hold，
        # DNS 也 NXDOMAIN —— 域名真在删。
        self.assertEqual(oracle.judge(observation(rdap_detail="pending delete,inactive", dns=3)),
                         "dead")

    def test_pending_delete_but_still_serving_is_alive(self):
        # `the-star.co.ke` 实测：RDAP 状态 `inactive`，但 DNS 能解析、
        # Wayback 6 天前还是 200。删除流程没走完，域名仍在服务。
        # 这里判死会反过来冤枉系统——它判 alive 是对的。
        obs = observation(rdap_detail="inactive", dns=0,
                          wayback_status="200", wayback_age=6)
        self.assertEqual(oracle.judge(obs), "alive")

    def test_pending_delete_without_recent_capture_is_dead(self):
        # 域名在删、又没人近期读到过：证据倾向于死。
        self.assertEqual(oracle.judge(observation(rdap_detail="pending delete", dns=0)), "dead")


class TransientButDeadTest(unittest.TestCase):
    """系统判 transient 不等于判活。"""

    def test_transient_with_dead_domain_is_not_a_hard_error(self):
        # `docs.aviationapi.com` 实测：子域 NXDOMAIN，系统抓取失败判 transient。
        # 这是保守，不是"把死站当活"。
        self.assertEqual(oracle.relation("transient", "dead"), "transient_but_dead")
        self.assertNotIn("transient_but_dead", oracle.HARD_ERRORS)

    def test_alive_with_dead_domain_is_still_a_hard_error(self):
        self.assertEqual(oracle.relation("alive", "dead"), "system_alive_domain_gone")
        self.assertIn("system_alive_domain_gone", oracle.HARD_ERRORS)


if __name__ == "__main__":
    unittest.main()
