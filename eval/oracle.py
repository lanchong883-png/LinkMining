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

    RDAP         注册局 RDAP（IANA bootstrap 直连）  域名还注册着吗、是否 pending delete
    NS 记录      DoH 查 type=NS                      NS 是否指向停放商
    Wayback      web.archive.org/cdx/                别人最后一次抓到什么状态码
    Common Crawl index.commoncrawl.org/              同上，但抓得比 Wayback 勤
    urlscan      urlscan.io/api/v1/                  不同 IP 的扫描结果，带截图

## 五个通道不是五个独立证人，是三类

    ┌ 注册层 ─ RDAP / NS 记录        官方数据库 + 实时 DNS，和抓取完全无关
    ├ 爬虫层 ─ Wayback / CC / urlscan 都是爬虫，抓不到的东西都抓不到
    └ 我们自己 ─ 抓取结果             和上面两类无关

这个区分决定了怎么用它们：

- **跨类**说法不一致，才是真冲突，值得看（`report.py` 只统计跨类冲突）。
- **同类**说法一致不算验证。Wayback 和 Common Crawl 同时"没记录"，
  只能算一条证据，不是两条——它们对 `blocked` 站会同时看不见，是同一个盲区。
- 所以 `seen_ok` 用 `or` 连接是对的（任意一个说有就算有），但反方向
  "都没记录"不能叠加计票。

停放只能靠注册层判：**停放页返回 200**，HTTP 层分不出它和正常站。
实测 `blague.xyz` 的 Common Crawl 记录是 200、`orbic.ai` 是 301，
但它们的 NS 分别指向 `park-my-domain.net` 和 `launch2.spaceship.net`。

五个通道都不需要 API key。urlscan 匿名有速率限制（约 100 次/分钟），
Wayback 和 Common Crawl 都会偶发 429/504，脚本里都做了节流和重试。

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
    "id", "hostname", "registrable", "site_verdict", "site_reason", "label",
    "oracle_state", "relation",
    "rdap_state", "rdap_detail", "dns_status",
    "wayback_last", "wayback_status", "wayback_age_days",
    "crawl_last", "crawl_status", "crawl_age_days",
    "urlscan_last", "urlscan_status", "urlscan_age_days",
    "parking_state", "parking_ns",
]

# 缓存里按通道判断"这次是不是失败了"。补抓（`--retry-errors`）和
# "别让这次的失败盖掉上次的成功"都用这张表，加通道时只改这一处。
CHANNELS = ("rdap", "wayback", "urlscan", "crawl", "parking_ns")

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

# 停放商的 NS。**必须用 DNS 判停放，不能用 HTTP**：停放页返回 200，和正常站一模一样。
# 实测 `blague.xyz` 的 Common Crawl 记录是 200、`orbic.ai` 是 301，光看 HTTP 会判它们活着。
# 而它们的 NS 分别指向 `park-my-domain.net` 和 `launch1.spaceship.net`——DNS 层的配置
# 骗不了人，而且和我们能不能抓到页面完全无关。
#
# **不要加 `domaincontrol.com`**：GoDaddy 的正常托管站也用这个 NS，加了会把一片活站判成停放。
PARKING_NS = (
    "park-my-domain",
    "sedoparking",
    "parkingcrew",
    "bodis.com",
    "above.com",
    "dan.com",
    "afternic",
    "hugedomains",
    "domainsponsor",
    "parklogic",
    "buydomains",
    "namefind",
    "undeveloped.com",
    "domainmarket",
    "parked.com",
    "parkingpage",
    "launch1.spaceship",
    "launch2.spaceship",
)

# Common Crawl 索引：最新一批通常是当月或上月，比 Wayback 的抓取勤。
# `collinfo.json` 每天取一次就够，索引批次不会一天换两次。
CC_INFO_URL = "https://index.commoncrawl.org/collinfo.json"
_CC = {"index": "", "loaded_at": 0.0}
_CC_LOCK = threading.Lock()
# 熔断。实测 2026-12-01 晚间这个接口整体连不上（ConnectError，5 秒超时），
# 611 条每条都等 5 秒就是 50 分钟白等。连续失败 5 次就整轮跳过，
# 和 DoH 的熔断是同一个道理：**对方挂了不该拖死我们**。
_CC_STATE = {"consecutive_failures": 0, "gave_up": False}
_CC_FAIL_LIMIT = 5

# 节流：三个通道都是公共免费服务，比想象中脆。第一版按 0.4s/0.7s 跑，115 个域名
# 撞出 90 个 Wayback 429、58 个 urlscan rate_limited、41 个 RDAP 429——**整轮白跑**。
# 现在的间隔是按实测被限流的速率倒推的，宁可慢：一轮 115 个域名约 10 分钟，
# 但有缓存，第二次跑几乎瞬间。
_THROTTLE_LOCK = threading.Lock()
_THROTTLE_LAST = {}
_THROTTLE_GAP = {"urlscan": 2.5, "wayback": 3.5, "rdap": 0.5, "crawl": 0.8, "doh": 0.15}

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
    # 注册时间用来区分两件性质完全不同的事：**当初判错**（域名一直在）
    # 和**死了又被人重新注册**（域名换了主人）。隔月回看时如果只看到"现在活着"
    # 就记一笔误杀，会把正常周转也算成我们的错。
    registered_at = ""
    for event in data.get("events") or []:
        if (event.get("eventAction") or "").lower() == "registration":
            registered_at = (event.get("eventDate") or "")[:10]
            break
    return {
        "state": "registered",
        "detail": ",".join(data.get("status") or []) or "registered",
        "domain": domain,
        "registered_at": registered_at,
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


_TYPE_CODES = {"A": 1, "NS": 2, "CNAME": 5}


def _doh_records(host, rtype, client):
    """DoH 查指定类型的记录，返回 (状态码, 记录列表)。

    复用 `downloads.DOH_ENDPOINTS` 的端点轮换（`dns.google` / `cloudflare-dns.com` /
    `doh.pub`），但没复用 `downloads.dns_status`——那个只回答"解析不解析"，
    不返回记录内容，而判停放要看 NS 具体指向谁。
    """
    for endpoint in downloads.DOH_ENDPOINTS:
        try:
            _throttle("doh")
            response = client.get(endpoint, params={"name": host, "type": rtype},
                                  headers={"accept": "application/dns-json"}, timeout=10)
        except httpx.HTTPError:
            continue
        if response.status_code != 200:
            continue
        try:
            data = response.json()
        except ValueError:
            continue
        status = data.get("Status")
        records = [
            answer.get("data") or ""
            for answer in data.get("Answer") or []
            if answer.get("type") == _TYPE_CODES.get(rtype)
        ]
        return status, records
    return None, []


def _parking_marker(nameservers):
    """NS 列表里第一个命中停放商的标记，没命中返回空串。"""
    for ns in nameservers:
        for marker in PARKING_NS:
            if marker in ns:
                return marker
    return ""


def parking_ns(host, client):
    """DNS 的 NS 记录指向停放商 → 停放证据。

    这是 `parked` 唯一能独立验证的通道。HTTP 层做不到：停放页是 200，
    正文也正常渲染，和"一个小而正常的站"在状态码上没区别。
    """
    status, records = _doh_records(host, "NS", client)
    if status is None:
        return {"state": "error", "detail": "doh_failed", "nameservers": []}
    nameservers = [record.lower().rstrip(".") for record in records if record]
    if status != 0 or not nameservers:
        # NXDOMAIN 或没有 NS：不是停放，是别的（死了/解析不了）。
        return {"state": "none", "detail": f"dns_status_{status}", "nameservers": nameservers}
    marker = _parking_marker(nameservers)
    if marker:
        return {"state": "parking", "detail": marker, "nameservers": nameservers}
    return {"state": "none", "detail": "", "nameservers": nameservers}


def _cc_index(client):
    """Common Crawl 最新索引批次，如 `CC-MAIN-2026-47`。

    取到就缓存一天；**取不到只缓存 10 分钟**。第一版判断条件是"索引非空"，
    失败时永远为空，于是每条域名都重新请求一次 collinfo.json、每条等 5 秒——
    611 条白等 50 分钟。缓存失败结果本身就是一种熔断。
    """
    with _CC_LOCK:
        ttl = 86400 if _CC["index"] else 600
        if _CC["loaded_at"] and time.time() - _CC["loaded_at"] < ttl:
            return _CC["index"]
        index = ""
        try:
            response = client.get(CC_INFO_URL, timeout=15)
            if response.status_code == 200:
                index = (response.json()[0] or {}).get("id") or ""
        except (httpx.HTTPError, ValueError, IndexError, TypeError):
            index = ""
        _CC["index"] = index
        _CC["loaded_at"] = time.time()
        return index


def crawl(host, client):
    """Common Crawl 视角：最近一次被抓是什么状态码。

    补的是 Wayback 的短板——Wayback 对冷门站抓得很稀，90 天窗口里常常一条都没有，
    于是大量域名落到 `unobserved`。实测 Common Crawl 的当月索引里，
    几个 Wayback 查不到的站（`seriouspony.com`、`blague.xyz`）都有 11 月的记录。
    """
    index = _cc_index(client)
    if not index:
        # 连索引表都拿不到，说明对方整体不可用——计进熔断，别每条都试。
        _CC_STATE["consecutive_failures"] += 1
        if _CC_STATE["consecutive_failures"] >= _CC_FAIL_LIMIT:
            _CC_STATE["gave_up"] = True
        return {"state": "error", "detail": "no_index"}
    if _CC_STATE["gave_up"]:
        # 本轮已经确认对方不可用，直接跳过，不再每条等 5 秒超时。
        return {"state": "skipped", "detail": "circuit_open"}
    response = None
    # 这个接口时不时 504，实测 6 个域名里有 2 个撞上。是它自己的问题，
    # 不是"查不到"，重试一次能救回大半。
    for attempt in range(2):
        try:
            response = _get(client, f"https://index.commoncrawl.org/{index}-index", "crawl",
                            params={"url": host, "output": "json", "limit": "5"})
        except httpx.HTTPError as error:
            _CC_STATE["consecutive_failures"] += 1
            if _CC_STATE["consecutive_failures"] >= _CC_FAIL_LIMIT:
                _CC_STATE["gave_up"] = True
            return {"state": "error", "detail": type(error).__name__}
        if response.status_code < 500:
            break
        if attempt == 0:
            time.sleep(1.0)
    if response.status_code < 500:
        # 能拿到响应就说明对方活着，重置计数。
        _CC_STATE["consecutive_failures"] = 0
    if response.status_code == 404:
        return {"state": "none", "detail": "no_record"}
    if response.status_code != 200:
        return {"state": "error", "detail": f"http_{response.status_code}"}
    rows = []
    for line in response.text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    if not rows:
        return {"state": "none", "detail": "no_record"}
    latest = max(rows, key=lambda row: str(row.get("timestamp") or ""))
    stamp = str(latest.get("timestamp") or "")
    return {
        "state": "ok",
        "last": stamp,
        "status": str(latest.get("status") or ""),
        "age_days": _age_days(stamp),
    }


def observe(host, client, channels=None):
    """对一个域名取观测。`channels` 限定只跑哪几个，补抓时用。

    **DNS 查完整主机名，不是注册域**：RDAP 只认注册域（`ekiten.jp`），但 DNS 要问
    `pro.ekiten.jp` 本身。第一版这里传了 `registrable(host)`，结果子域已经 NXDOMAIN
    了、父域还正常解析，`pro.ekiten.jp` 被记成"域名存在"，凭空多出一条误杀。
    """
    wanted = set(channels) if channels else set(CHANNELS)
    result = {"hostname": host}
    if "rdap" in wanted:
        result["rdap"] = rdap(host, client)
    if "wayback" in wanted:
        result["wayback"] = wayback(host, client)
    if "urlscan" in wanted:
        result["urlscan"] = urlscan(host, client)
    if "crawl" in wanted:
        result["crawl"] = crawl(host, client)
    if "parking_ns" in wanted:
        result["parking_ns"] = parking_ns(host, client)
    # DNS 解析状态是"判定用的输入"，不是独立通道。补抓（`channels` 限定）时
    # 缓存里已经有，没必要重查——`dns_status` 和 `parking_ns` 各查一次 DoH，
    # 一次约 2 秒，611 条要多花 40 分钟。合并时保留旧值即可。
    if channels is None or "dns" in wanted:
        dns = downloads.dns_status(host)
        result["dns_status"] = dns
        # 标记这次 DNS 是按哪个主机名查的。旧缓存按注册域查过一轮，`main` 里靠这个
        # 标记找出需要重算的条目，没有它就会每轮都全量重查一遍 DoH。
        result["dns_host"] = host
    else:
        dns = None
    # `clippings.me` 实测：RDAP 404，但 Wayback 17 天前 200、urlscan 1 天前 200。
    # `.me` 这类 TLD 的注册局 RDAP 支持并不完整，**404 不等于域名不存在**。
    # 标成单独的状态，免得读 CSV 的人把注册局的缺口当成死站证据。
    rdap_result = result.get("rdap")
    if rdap_result and rdap_result["state"] == "not_found" and dns is not None and dns == 0:
        rdap_result["state"] = "not_found_but_resolves"
        rdap_result["detail"] = "rdap_404_dns_ok"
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
    seen_ok = (_recently_ok(obs["wayback"]) or _recently_ok(obs["urlscan"])
               or _recently_ok(obs.get("crawl") or {}))
    dns = obs.get("dns_status")
    marks = (obs["rdap"].get("detail") or "").lower()
    deleting = any(mark in marks for mark in DEAD_STATUSES)

    # DNS NXDOMAIN 是"此刻"的事实，优先于任何历史观测。`pro.ekiten.jp` 实测：
    # urlscan 14 天前还是 200，但三个独立 DoH 端点一致返回 NXDOMAIN——子域已经删了。
    # 拿 14 天前的记录说它活着，是把历史当现在。
    if dns == 3:
        return "dead"

    # RDAP 的 `pending delete` / `redemption period` 比停放更确定：域名正在被删除。
    # **但要看它现在还能不能用**：`the-star.co.ke` 实测 RDAP 状态是 `inactive`，
    # 而 DNS 能解析、Wayback 6 天前还是 200——删除流程没走完，域名仍在服务。
    # 这时候判死会反过来冤枉系统（它判 alive 是对的）。
    # `codeui.co.in` 是反例：pending delete + DNS 也 NXDOMAIN，那是真在删。
    if rdap_state == "registered" and deleting:
        if dns == 0 and seen_ok:
            return "alive"
        return "dead"

    # 停放：NS 指向停放商。这是 `parked` 唯一能独立验证的证据——
    # 停放页返回 200，HTTP 层分不出它和正常站，但 DNS 配置分得出。
    if (obs.get("parking_ns") or {}).get("state") == "parking":
        return "parked"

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
        if system == "dead":
            return "ok"
        if system == "transient":
            # `transient` 是"待观察"，系统**没有判活**。oracle 说死了只是
            # "可以更早下结论"，不是"把死站当活"。
            # 实测 `docs.aviationapi.com`：子域 NXDOMAIN，系统抓取失败判 transient，
            # 这是保守而不是错。把它记成漏杀会让误判率虚高。
            return "transient_but_dead"
        return "system_alive_domain_gone"
    if oracle == "parked":
        if system == "parked":
            return "ok"
        if system == "alive":
            # NS 指向停放商，系统却判了 alive —— 漏判停放。
            return "system_missed_parking"
        # 系统判 blocked/transient：DNS 说停放，但 HTTP 层没读到，
        # 这不是错判，是两类证据各自成立。
        return "parked_but_alive"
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
            # 系统判停放，但 DNS 没指向停放商。多半是 `account_suspended` /
            # `server_placeholder` 这类"站点在、内容无效"，不是真停放。
            return "parked_but_alive"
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

    # todo 的每一项是 (host, channels)：新域名跑全部通道，补抓只跑缺的那几个。
    # 不这么分的话，加一个新通道就得把 Wayback（3.5s/个）全量重跑一遍，
    # 611 条要多花一小时，纯粹浪费。
    todo = [(host, None) for host in hosts if host not in cache]
    if args.retry_errors and not args.refresh:
        for host in hosts:
            if host not in cache:
                continue
            missing = [
                channel for channel in CHANNELS
                # 通道整个缺失也要补：加新通道之后，旧缓存里的条目没有这个键，
                # 只认 error 就永远补不上。
                # `skipped` 也要补：那是本轮熔断跳过的，不是"查过但没有"。
                if channel not in cache[host]
                or (cache[host].get(channel) or {}).get("state") in ("error", "skipped")
            ]
            if missing:
                todo.append((host, missing))
    print(f"域名 {len(hosts)} 个，缓存命中 {len(hosts) - len(todo)}，待抓 {len(todo)}",
          flush=True)

    if todo:
        with httpx.Client(timeout=args.timeout, trust_env=False, follow_redirects=True,
                          headers={"User-Agent": USER_AGENT}) as client:
            mapping = _bootstrap_map(client)
            print(f"RDAP bootstrap：{len(mapping)} 个 TLD 有注册局服务", flush=True)
            done = 0
            # 每 50 条落一次盘。611 条要跑一小时，中途被 Ctrl-C 或者网络断了，
            # 只在结尾存一次等于整轮白跑——第一次跑 611 条就是这么丢的。
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                futures = {
                    pool.submit(observe, host, client, channels): host
                    for host, channels in todo
                }
                try:
                    for future in as_completed(futures):
                        host = futures[future]
                        try:
                            fresh = future.result()
                        except Exception as error:  # noqa: BLE001 - 单个域名失败不能中断整轮
                            fresh = {"hostname": host,
                                     "error": f"{type(error).__name__}: {error}"}
                        # 逐通道合并，不是整体替换：补抓只带回缺失的那几个通道，
                        # 直接覆盖会把缓存里已有的 Wayback 结果冲掉。
                        old = cache.get(host) or {}
                        merged = dict(old)
                        for channel in CHANNELS:
                            new = fresh.get(channel)
                            if new is None:
                                continue
                            # 补抓时别让这次的失败盖掉上次的成功：某个通道这次 429 了，
                            # 上次拿到的数据仍然是有效证据。
                            if (new.get("state") == "error"
                                    and (old.get(channel) or {}).get("state") == "ok"):
                                continue
                            merged[channel] = new
                        for key in ("dns_status", "dns_host"):
                            if key in fresh:
                                merged[key] = fresh[key]
                        merged["hostname"] = host
                        cache[host] = merged
                        done += 1
                        if done % 10 == 0 or done == len(todo):
                            print(f"  已抓 {done}/{len(todo)}", flush=True)
                        if done % 50 == 0:
                            save_cache(cache_path, cache)
                finally:
                    save_cache(cache_path, cache)
                    print(f"  已保存 {done} 条到缓存", flush=True)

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
        cc = obs.get("crawl") or {}
        park = obs.get("parking_ns") or {}
        out_rows.append({
            "id": row.get("id", ""),
            "hostname": host,
            "registrable": registrable(host),
            "site_verdict": system,
            # 系统为什么这么判。评估 dead 时要按原因分开看：
            # `dns_nxdomain` 是域名没了，`http_404` 只是这个地址没了——
            # 后者域名活着、服务器也在应答，把它算进"误杀"会冤枉系统。
            "site_reason": row.get("note", ""),
            "label": row.get("label", ""),
            "oracle_state": state,
            "relation": rel,
            "rdap_state": (obs.get("rdap") or {}).get("state", ""),
            "rdap_detail": (obs.get("rdap") or {}).get("detail", ""),
            "dns_status": obs.get("dns_status") if obs.get("dns_status") is not None else "",
            "wayback_last": wb.get("last", ""),
            "wayback_status": wb.get("status", ""),
            "wayback_age_days": wb.get("age_days") if wb.get("age_days") is not None else "",
            "crawl_last": cc.get("last", ""),
            "crawl_status": cc.get("status", ""),
            "crawl_age_days": cc.get("age_days") if cc.get("age_days") is not None else "",
            "urlscan_last": us.get("last", ""),
            "urlscan_status": us.get("status", ""),
            "urlscan_age_days": us.get("age_days") if us.get("age_days") is not None else "",
            "parking_state": park.get("state", ""),
            "parking_ns": "|".join(park.get("nameservers") or []),
        })

    with Path(args.output).open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(out_rows)

    total = len(out_rows)
    hard = sum(counts.get(key, 0) for key in HARD_ERRORS)
    print()
    print(f"样本 {total} 条，写入 {args.output}")
    if _CC_STATE["gave_up"]:
        print("注意：Common Crawl 本轮连续失败已熔断跳过——覆盖率会偏低，"
              "不是站点本身的问题。稍后重跑 --retry-errors 会补上。")
    print(f"硬错判 {hard} 条（{hard / total:.1%}）")
    for key in sorted(counts, key=lambda k: -counts[k]):
        print(f"  {key:<26} {counts[key]:>3}")
    print()
    print("关系说明：")
    print("  ok                        判定与客观状态一致")
    print("  blocked_but_alive         站活着、我们读不到——本来就该判 blocked，不是错判")
    print("  transient_but_alive       没应答但站活着——待观察，连着 escalate 到 dead 的风险")
    print("  false_dead                我们判死但域名在且别人读得到——误杀，要看")
    print("  system_alive_domain_gone  我们判活但域名已注销——把死站当活，要看")
    print("  system_missed_parking     NS 指向停放商，我们判了 alive——漏判停放，要看")
    print("  parked_but_alive          我们判停放但 NS 没指向停放商——多半是站点挂起/默认页")
    print("  false_dead_weak           我们判死、域名在、但近期没人观测到——证据不足，不算错判")
    print("  unobserved                域名在但近期没人记录到 2xx/3xx，oracle 不下结论")


if __name__ == "__main__":
    main()
