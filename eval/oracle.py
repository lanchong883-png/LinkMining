"""用第三方独立观测生成"站点客观状态"，替代人工标注。

## 为什么

人工标注是这套评估里最贵、最会过期的一环。118 条标注是 2026-11-30 做的，第二天
重测就有 4 条"标注与现状不符"（见 [evaluation.md](../docs/evaluation.md) 7.7）；要把
置信区间收窄到 ±2 个百分点得 500 条以上，成本线性涨，而且**标注越多过期得越快**。

但标注真正在回答的问题只有两个：

    这个域名还在吗？         → RDAP 回答，注册局给的硬证据
    别人最近读得到吗？       → Wayback / urlscan 回答，第三方通道

两个都不需要人来判断。人之所以被拉进来，是因为**系统自己既是被告又是证人**：
"我们读不到"和"站点死了"用同一批证据分不开，只能靠人再抓一遍来仲裁。换一个
观测者，这两件事就分开了。

## 三个通道

    RDAP      https://rdap.org/domain/<注册域>   ICANN 强制，所有 gTLD 注册局都提供
    Wayback   https://web.archive.org/cdx/       Internet Archive 的抓取历史
    urlscan   https://urlscan.io/api/v1/         安全社区扫描，来自不同 IP，带截图

三者都不需要 API key。urlscan 匿名有速率限制（约 100 次/分钟），脚本里做了节流。

## 这不是"标准答案"，是"另一个证人"

它也有盲区（见文件末尾），所以输出的是**每条的证据和关系**，不是一句"判对了/判错了"。
`relation` 列里只有两种是硬错判：

    false_dead                  我们判死，但域名在、别人也读得到  → 误杀
    system_alive_domain_gone    我们判活，但域名已注销           → 把死站当活

其余（`blocked_but_alive`、`transient_but_alive`）是**口径差异不是错判**：站活着，
我们读不到，本来就该判 `blocked`。

## 用法

    python eval/oracle.py --input eval/sites-2026-11-30.csv \
                          --output eval/sites-2026-11-30.oracle.csv

结果缓存在 `tmp/oracle-cache.json`，重跑只补缺失的域名——Wayback 很慢，别每次都重抓。
"""

import argparse
import csv
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from linkmining import downloads  # noqa: E402

FIELDS = [
    "id", "hostname", "registrable", "site_verdict", "label", "oracle_state", "relation",
    "rdap_state", "rdap_detail", "dns_status",
    "wayback_last", "wayback_status", "wayback_age_days",
    "urlscan_last", "urlscan_status", "urlscan_age_days",
]

# 二级公共后缀。不是完整 PSL——完整 PSL 要下载 250KB 再实现通配符和例外规则，
# 而这个脚本只需要不把 `gob.pe` 当成注册域。表外的后缀按"最后两段"处理。
# 评估集 115 个域名里只有 5 个落在表里，覆盖够了；真要用到别的后缀再往里加。
SECOND_LEVEL = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "net.uk", "sch.uk",
    "co.jp", "ne.jp", "or.jp", "ac.jp", "go.jp",
    "co.in", "net.in", "org.in", "gen.in", "firm.in",
    "com.br", "net.br", "org.br", "gov.br",
    "com.pe", "gob.pe", "org.pe", "net.pe",
    "co.ao", "co.nz", "net.nz", "org.nz",
    "com.au", "net.au", "org.au", "edu.au", "gov.au",
    "co.za", "com.cn", "net.cn", "org.cn", "gov.cn",
    "com.tw", "com.hk", "com.sg", "com.mx", "com.ar", "co.il",
}

# 观测窗口。Wayback 对一个已经死掉的站，最后一条记录可能是几个月前的 200——
# 窗口放太宽会把死站读成活站。90 天是权衡：覆盖"每月至少有人抓一次"的站，
# 又不至于把停更半年的站算成活的。这个值是拍的，但**方向明确**：宁可判
# unobserved（不下结论），不要拿旧记录当今天的证据。
RECENT_DAYS = 90

# RDAP 的注册状态里，这几个意味着域名实际上已经不可用（正在删除 / 赎回期 / 被注册局冻结）。
# 出现它们时，即使 Wayback 还有旧的 200 记录，也不能算活站。
DEAD_STATUSES = (
    "pending delete",
    "redemption period",
    "inactive",
    "server hold",
    "client hold",
)

# 节流：三个通道都是公共免费服务，比想象中脆。第一版按 0.4s/0.7s 跑，115 个域名
# 撞出 90 个 Wayback 429、58 个 urlscan rate_limited、41 个 RDAP 429——**整轮白跑**。
# 现在的间隔是按实测被限流的速率倒推的，宁可慢：一轮 115 个域名约 10 分钟，
# 但有缓存，第二次跑几乎瞬间。
_THROTTLE_LOCK = threading.Lock()
_THROTTLE_LAST = {}
_THROTTLE_GAP = {"urlscan": 2.5, "wayback": 3.5, "rdap": 0.5}

# Wayback 官方要求带能联系上的 UA，匿名空 UA 会被更早限流。
USER_AGENT = "LinkMining-Eval/0.1 (site-verdict oracle; +https://github.com/lanchong883-png)"

# IANA 的 RDAP bootstrap 表：TLD → 注册局 RDAP 根地址。`rdap.org` 是个跳板，
# 所有请求都挤在它一个域名上，429 来得很快；直连注册局等于把流量摊到 1203 个 TLD
# 各自的服务器上。ccTLD 大多不提供 RDAP（`.me` `.io` `.pe` `.ao` `.jp` `.im` 都没有），
# 这类域名只能靠 DNS 和第三方观测，脚本里会明确标 `no_rdap_for_tld`。
BOOTSTRAP_URL = "https://data.iana.org/rdap/dns.json"
_BOOTSTRAP = {"data": {}, "loaded_at": 0.0}
_BOOTSTRAP_LOCK = threading.Lock()


def _bootstrap_map(client):
    """TLD → RDAP 根地址。缓存 7 天，放 `tmp/` 里，和 oracle 缓存同处。"""
    with _BOOTSTRAP_LOCK:
        fresh = time.time() - _BOOTSTRAP["loaded_at"] < 7 * 86400
        if _BOOTSTRAP["data"] and fresh:
            return _BOOTSTRAP["data"]
        path = ROOT / "tmp" / "rdap-bootstrap.json"
        text = ""
        if path.exists() and time.time() - path.stat().st_mtime < 7 * 86400:
            text = path.read_text(encoding="utf-8")
        else:
            try:
                response = client.get(BOOTSTRAP_URL, timeout=30)
                if response.status_code == 200:
                    text = response.text
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(text, encoding="utf-8")
            except httpx.HTTPError:
                text = ""
        mapping = {}
        try:
            for tlds, urls in json.loads(text)["services"]:
                for tld in tlds:
                    if urls:
                        mapping[tld.lower()] = urls[0]
        except (ValueError, KeyError, TypeError):
            mapping = {}
        _BOOTSTRAP["data"] = mapping
        _BOOTSTRAP["loaded_at"] = time.time()
        return mapping


def _get(client, url, channel, params=None, attempts=3):
    """带节流和 429 退避的 GET。429 不是"查不到"，等一会再来。"""
    response = None
    for attempt in range(attempts):
        _throttle(channel)
        try:
            response = client.get(url, params=params)
        except httpx.HTTPError:
            if attempt == attempts - 1:
                raise
            time.sleep(1.5 * (attempt + 1))
            continue
        if response.status_code != 429:
            return response
        if attempt < attempts - 1:
            time.sleep(2.0 * (attempt + 1))
    return response


def _throttle(channel):
    gap = _THROTTLE_GAP.get(channel, 0.2)
    with _THROTTLE_LOCK:
        now = time.monotonic()
        wait = _THROTTLE_LAST.get(channel, 0.0) + gap - now
        if wait > 0:
            time.sleep(wait)
            now = time.monotonic()
        _THROTTLE_LAST[channel] = now


def registrable(host):
    """取注册域（RDAP 只接受注册域，子域会 404）。"""
    host = (host or "").strip().lower().strip(".")
    host = host.removeprefix("www.")
    if not host or "." not in host:
        return ""
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in SECOND_LEVEL:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _age_days(stamp):
    """把 CDX 的 14 位时间戳或 urlscan 的 ISO 时间转成"几天前"。"""
    if not stamp:
        return None
    text = str(stamp)
    try:
        if len(text) >= 14 and text[:14].isdigit():
            moment = datetime.strptime(text[:14], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        else:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return (datetime.now(UTC) - moment).days


def rdap(host, client):
    """注册局视角：这个域名还注册着吗。

    只有 **404 是"确认不存在"**；其它非 200（403/429/500）一律算"查不了"，
    不能拿它判死。ccTLD 没有 RDAP 服务时直接标 `no_rdap_for_tld`，
    不要走 `rdap.org` 拿一个假的 404 回来。
    """
    domain = registrable(host)
    if not domain:
        return {"state": "unknown", "detail": "no_domain", "domain": ""}
    base = _bootstrap_map(client).get(domain.rsplit(".", 1)[-1])
    if not base:
        return {"state": "unknown", "detail": "no_rdap_for_tld", "domain": domain}
    try:
        response = _get(client, f"{base.rstrip('/')}/domain/{domain}", "rdap")
    except httpx.HTTPError as error:
        return {"state": "unknown", "detail": type(error).__name__, "domain": domain}
    if response.status_code == 404:
        return {"state": "not_found", "detail": "rdap_404", "domain": domain}
    if response.status_code != 200:
        return {"state": "unknown", "detail": f"http_{response.status_code}", "domain": domain}
    try:
        data = response.json()
    except ValueError:
        return {"state": "unknown", "detail": "bad_json", "domain": domain}
    return {
        "state": "registered",
        "detail": ",".join(data.get("status") or []) or "registered",
        "domain": domain,
    }


def wayback(host, client):
    """Internet Archive 视角：别人最后一次抓到的是什么。"""
    params = {
        "url": host,
        "output": "json",
        "limit": "-5",
        "fl": "timestamp,statuscode",
    }
    try:
        response = _get(client, "http://web.archive.org/cdx/search/cdx", "wayback", params=params)
    except httpx.HTTPError as error:
        return {"state": "error", "detail": type(error).__name__}
    if response.status_code != 200:
        return {"state": "error", "detail": f"http_{response.status_code}"}
    text = response.text.strip()
    if not text:
        return {"state": "none", "detail": "no_capture"}
    try:
        rows = json.loads(text)
    except ValueError:
        return {"state": "error", "detail": "bad_json"}
    if len(rows) < 2:
        return {"state": "none", "detail": "no_capture"}
    body = rows[1:]  # 第一行是表头
    last = body[-1]
    stamp = last[0] if len(last) > 0 else ""
    status = str(last[1]) if len(last) > 1 else ""
    # 只留原始事实，"活不活"交给 `_recently_ok` 现算。原来在这里算好一个
    # `recent_ok` 存进缓存，改了判定口径它不会跟着变，静默给出旧答案。
    return {
        "state": "ok",
        "last": stamp,
        "status": status,
        "age_days": _age_days(stamp),
    }


def urlscan(host, client):
    """安全社区视角：别人从不同 IP 扫描时看到了什么。"""
    try:
        response = _get(client, "https://urlscan.io/api/v1/search/", "urlscan",
                        params={"q": f"domain:{host}", "size": 1})
    except httpx.HTTPError as error:
        return {"state": "error", "detail": type(error).__name__}
    if response.status_code == 429:
        return {"state": "error", "detail": "rate_limited"}
    if response.status_code != 200:
        return {"state": "error", "detail": f"http_{response.status_code}"}
    try:
        data = response.json()
    except ValueError:
        return {"state": "error", "detail": "bad_json"}
    results = data.get("results") or []
    if not results:
        return {"state": "none", "detail": "no_scan"}
    top = results[0]
    status = (top.get("page") or {}).get("status")
    when = (top.get("task") or {}).get("time") or ""
    age = _age_days(when)
    return {
        "state": "ok",
        "last": when,
        "status": status,
        "age_days": age,
        "screenshot": top.get("screenshot") or "",
    }


def observe(host, client):
    """对一个域名取三条通道的观测。DNS 用项目自己的 DoH，和判定链路同源。

    **DNS 查完整主机名，不是注册域**：RDAP 只认注册域（`ekiten.jp`），但 DNS 要问
    `pro.ekiten.jp` 本身。第一版这里传了 `registrable(host)`，结果子域已经 NXDOMAIN
    了、父域还正常解析，`pro.ekiten.jp` 被记成"域名存在"，凭空多出一条误杀。
    """
    dns = downloads.dns_status(host)
    result = {
        "hostname": host,
        "rdap": rdap(host, client),
        "wayback": wayback(host, client),
        "urlscan": urlscan(host, client),
        "dns_status": dns,
    }
    # `clippings.me` 实测：RDAP 404，但 Wayback 17 天前 200、urlscan 1 天前 200。
    # `.me` 这类 TLD 的注册局 RDAP 支持并不完整，**404 不等于域名不存在**。
    # 标成单独的状态，免得读 CSV 的人把注册局的缺口当成死站证据。
    if result["rdap"]["state"] == "not_found" and dns == 0:
        result["rdap"]["state"] = "not_found_but_resolves"
        result["rdap"]["detail"] = "rdap_404_dns_ok"
    return result


def _recently_ok(observation):
    """这条观测能不能证明"服务器最近在正常服务"。

    **不用缓存里的 `recent_ok` 布尔值**：那是抓取那一刻算的，改了判定口径（比如
    把 3xx 也算活）之后，缓存里的旧布尔值不会跟着变——第一版就踩了这个坑，
    `showmelocal.com` 1 天前的 302 被记成"观测不到"，白白多出 49 条 unobserved。
    这里从 `status` 和 `age_days` 现算，缓存只当原始数据用。
    """
    if observation.get("state") != "ok":
        return False
    status = str(observation.get("status") or "")
    age = observation.get("age_days")
    if status[:1] not in ("2", "3") or age is None:
        return False
    return age <= RECENT_DAYS


def judge(obs):
    """把三条通道合成一个"站点客观状态"。

    只在**证据够硬**的时候下结论，其余一律 `unknown`/`unobserved`。
    这是刻意的：oracle 的价值在于"它说的都是对的"，宁可少说。
    """
    rdap_state = obs["rdap"]["state"]
    seen_ok = _recently_ok(obs["wayback"]) or _recently_ok(obs["urlscan"])
    dns = obs.get("dns_status")

    # DNS NXDOMAIN 是"此刻"的事实，优先于任何历史观测。`pro.ekiten.jp` 实测：
    # urlscan 14 天前还是 200，但三个独立 DoH 端点一致返回 NXDOMAIN——子域已经删了。
    # 拿 14 天前的记录说它活着，是把历史当现在。
    if dns == 3:
        return "dead"

    if rdap_state == "not_found":
        # RDAP 说没注册，而 DNS 没有返回 NXDOMAIN（否则上面已经判死了）——
        # 说明注册局这份数据不可靠，按"域名存在"处理。
        if dns == 0:
            return "alive" if seen_ok else "unobserved"
        return "unknown"

    if rdap_state == "not_found_but_resolves":
        # 注册局 RDAP 有缺口，域名实际存在。剩下的判断只看第三方观测。
        return "alive" if seen_ok else "unobserved"

    if rdap_state == "registered":
        # 注册状态本身就可能是"域名已经不可用"的证据。`codeui.co.in` 实测：
        # RDAP 返回 `pending delete,inactive,server hold,redemption period`，
        # 域名正在被删除；而 Wayback 36 天前那条 200 是删除前的事。
        # 只看 Wayback 会把它判成活站，反过来冤枉了系统——系统判 dead 是对的。
        marks = (obs["rdap"].get("detail") or "").lower()
        if any(mark in marks for mark in DEAD_STATUSES):
            return "dead"
        return "alive" if seen_ok else "unobserved"

    # RDAP 查不了（网络 / ccTLD 不支持）。这时只剩第三方观测和 DNS。
    if seen_ok:
        return "alive"
    if dns == 0:
        # 域名能解析、只是没人记录到 2xx/3xx：停放站、纯 API 站、刚上线的站都长这样。
        # 这是"没观测到"，不是"查不了"，分开计。
        return "unobserved"
    return "unknown"


def relation(system, oracle):
    """系统判定 vs 客观状态。只有 false_dead / system_alive_domain_gone 是硬错判。"""
    system = (system or "").strip()
    if oracle == "dead":
        return "ok" if system == "dead" else "system_alive_domain_gone"
    if oracle == "alive":
        if system == "dead":
            return "false_dead"
        if system == "alive":
            return "ok"
        if system == "blocked":
            return "blocked_but_alive"      # 我们被挡，站活着——本来就该判 blocked
        if system == "transient":
            return "transient_but_alive"    # 没应答但站活着——待观察
        if system == "parked":
            return "parked_but_alive"       # 域名活着；是不是停放 oracle 不回答
        return "system_empty" if not system else "system_other"
    if oracle == "unobserved":
        return "false_dead_weak" if system == "dead" else "unobserved"
    return "oracle_missing"


HARD_ERRORS = ("false_dead", "system_alive_domain_gone")


def load_cache(path):
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}


def save_cache(path, cache):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="第三方独立观测，替代人工标注")
    parser.add_argument("--input", required=True, help="评估集 CSV（要有 hostname 列）")
    parser.add_argument("--output", required=True, help="输出 CSV")
    parser.add_argument("--cache", default=str(ROOT / "tmp" / "oracle-cache.json"))
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--timeout", type=float, default=25.0)
    parser.add_argument("--refresh", action="store_true", help="忽略缓存，全部重抓")
    parser.add_argument("--retry-errors", action="store_true",
                        help="只重抓上次有通道失败的域名（429、超时），成功的复用缓存")
    args = parser.parse_args()

    rows = list(csv.DictReader(Path(args.input).open(encoding="utf-8-sig")))
    cache_path = Path(args.cache)
    cache = {} if args.refresh else load_cache(cache_path)

    hosts = []
    for row in rows:
        host = (row.get("hostname") or "").strip().lower()
        if host and host not in hosts:
            hosts.append(host)

    todo = [host for host in hosts if host not in cache]
    if args.retry_errors and not args.refresh:
        failed = [
            host for host in hosts
            if host in cache and any(
                (cache[host].get(channel) or {}).get("state") == "error"
                for channel in ("rdap", "wayback", "urlscan"))
        ]
        todo = list(dict.fromkeys(todo + failed))
    print(f"域名 {len(hosts)} 个，缓存命中 {len(hosts) - len(todo)}，待抓 {len(todo)}")

    if todo:
        with httpx.Client(timeout=args.timeout, trust_env=False, follow_redirects=True,
                          headers={"User-Agent": USER_AGENT}) as client:
            mapping = _bootstrap_map(client)
            print(f"RDAP bootstrap：{len(mapping)} 个 TLD 有注册局服务")
            done = 0
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                futures = {pool.submit(observe, host, client): host for host in todo}
                for future in as_completed(futures):
                    host = futures[future]
                    try:
                        fresh = future.result()
                    except Exception as error:  # noqa: BLE001 - 单个域名失败不能中断整轮
                        fresh = {"hostname": host, "error": f"{type(error).__name__}: {error}"}
                    # 补抓时别让这次的失败盖掉上次的成功：某个通道这次 429 了，
                    # 上次拿到的数据仍然是有效证据。
                    old = cache.get(host) or {}
                    for channel in ("rdap", "wayback", "urlscan"):
                        if ((fresh.get(channel) or {}).get("state") == "error"
                                and (old.get(channel) or {}).get("state") == "ok"):
                            fresh[channel] = old[channel]
                    cache[host] = fresh
                    done += 1
                    if done % 10 == 0 or done == len(todo):
                        print(f"  已抓 {done}/{len(todo)}")
        save_cache(cache_path, cache)

    # 缓存里可能有旧口径的 dns_status（按注册域查的）。按完整主机名重算一次，
    # 用 `dns_host` 打标记，避免每次重跑都再查 115 次 DoH。
    stale_dns = [host for host in hosts if host in cache and cache[host].get("dns_host") != host]
    if stale_dns:
        print(f"重算 {len(stale_dns)} 个域名的 DNS（旧缓存按注册域查的）")
        for host in stale_dns:
            cache[host]["dns_status"] = downloads.dns_status(host)
            cache[host]["dns_host"] = host
            time.sleep(0.15)
        save_cache(cache_path, cache)

    out_rows = []
    counts = {}
    for row in rows:
        host = (row.get("hostname") or "").strip().lower()
        obs = cache.get(host) or {}
        if "error" in obs:
            obs = {}
        state = judge(obs) if obs else "unknown"
        system = row.get("site_verdict") or ""
        rel = relation(system, state)
        counts[rel] = counts.get(rel, 0) + 1

        wb = obs.get("wayback") or {}
        us = obs.get("urlscan") or {}
        out_rows.append({
            "id": row.get("id", ""),
            "hostname": host,
            "registrable": registrable(host),
            "site_verdict": system,
            "label": row.get("label", ""),
            "oracle_state": state,
            "relation": rel,
            "rdap_state": (obs.get("rdap") or {}).get("state", ""),
            "rdap_detail": (obs.get("rdap") or {}).get("detail", ""),
            "dns_status": obs.get("dns_status") if obs.get("dns_status") is not None else "",
            "wayback_last": wb.get("last", ""),
            "wayback_status": wb.get("status", ""),
            "wayback_age_days": wb.get("age_days") if wb.get("age_days") is not None else "",
            "urlscan_last": us.get("last", ""),
            "urlscan_status": us.get("status", ""),
            "urlscan_age_days": us.get("age_days") if us.get("age_days") is not None else "",
        })

    with Path(args.output).open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(out_rows)

    total = len(out_rows)
    hard = sum(counts.get(key, 0) for key in HARD_ERRORS)
    print()
    print(f"样本 {total} 条，写入 {args.output}")
    print(f"硬错判 {hard} 条（{hard / total:.1%}）")
    for key in sorted(counts, key=lambda k: -counts[k]):
        print(f"  {key:<26} {counts[key]:>3}")
    print()
    print("关系说明：")
    print("  ok                        判定与客观状态一致")
    print("  blocked_but_alive         站活着、我们读不到——本来就该判 blocked，不是错判")
    print("  false_dead                我们判死但域名在且别人读得到——误杀，要看")
    print("  system_alive_domain_gone  我们判活但域名已注销——把死站当活，要看")
    print("  unobserved                域名在但 90 天内没人记录到 200，oracle 不下结论")


if __name__ == "__main__":
    main()
