"""站点存活与性质检测（Phase 2）。

入口发现回答的是"这站有没有投稿入口"，不回答"这站还活着吗"。库里 834 条 dead
是抓入口时顺带发现的，不是系统性检测——一个站今天 200、下个月变成停放页，
从 `entry_status` 上看不出来。

判定分五类，对应验收门槛"可区分正常、访问受限、临时失败、停放及持续失效"：

    alive      正常可访问
    parked     域名停放或待售（200，但内容不是真站点）
    blocked    访问受限（403/429、Cloudflare 挑战、robots 拒绝）
    transient  临时失败（超时、5xx、连接重置）——过几天可能就好，不能当死站
    dead       持续失效（DNS 无解析、404/410、域名过期）

`transient` 和 `dead` 必须分开：把 5xx 当死站会误杀正在维护的站点，这是入口
分析阶段踩过的同一个坑（`blocked` 不能当 `no_entry`）。
"""

import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import downloads
from .parsers import text as decode_text

# 停放页的标题或正文特征。要求整句出现，避免 "for sale" 撞上正常电商页面。
PARKED_PHRASES = (
    "this domain is for sale",
    "this domain may be for sale",
    "this domain name is for sale",
    "buy this domain",
    "domain is parked",
    "this domain has expired",
    "the domain has expired",
    "this domain is parked",
    "inquire about this domain",
    "make an offer on this domain",
    "域名出售",
    "此域名出售",
    "该域名正在出售",
    "域名停放",
)

# 标题里的停放句式。正文短语要求整句，标题可以放宽到"域名 + for sale"：
# `example.com is for sale` 是停放页的标准标题，但正文可能被停放商塞满模板文字，
# 靠"正文很短"这条兜不住。
#
# "for sale" 必须**紧跟**域名（中间只允许 is / is now / may be）。原来允许隔 20 个
# 字符，`Homefinder.com® | Homes for Sale`（房产站）就被判成停放——2026-11-30 评估集
# 里这一条就是这么错的。真停放页的标题是 `gingeroil.com for sale`、
# `Acrion.com is For Sale`，都还能命中。
PARKED_TITLE = re.compile(
    r"(this |the )?domain\b.{0,30}\bfor sale"
    r"|\bfor sale\b.{0,30}\bdomain\b"
    r"|(\.com|\.net|\.org|\.io|\.co)\b\s*(is\s+|is now\s+|may be\s+)?for sale"
    r"|\bfor sale\b\s*[|\-–—]\s*[\w-]+\.(com|net|org|io|co|ai)\b"
    r"|\bdomain (is )?parked\b",
    re.I,
)

# 停放商链接。**这条信号已经停用**（2026-11-30）。
#
# 原设计是"正文短 + 链到 Sedo/Dan/Afternic 等停放商"就算停放。全库实测：命中 3 次，
# **3 次全是误判**——`afternic.com` 链到自己、`keyworddiscovery.com` 链到 above.com、
# `whitebite.github.io` 是讲域名查询的页面顺手链了 Sedo。0/3 精度。
# 单条外链本来就不是证据：讲域名的正常站都会链停放商。
# 留着常量是为了让后来的人知道这条路走过、有数据否掉了，不要再加回来。
PARKING_HOSTS = (
    "sedo.com",
    "dan.com",
    "afternic.com",
    "hugedomains.com",
    "bodis.com",
    "parkingcrew.net",
    "above.com",
    "undeveloped.com",
    "domainmarket.com",
    "buydomains.com",
    "squadhelp.com",
)

# 服务器默认页。200 + 极短正文 + 这些特征，说明域名解析到了机器但站点没部署。
PLACEHOLDER_PHRASES = (
    "welcome to nginx",
    "apache2 ubuntu default page",
    "it works!",
    "this is the default welcome page",
    "index of /",
    "site not configured",
)

# 账号被停用。内容站被主机商封掉时常见，和域名过期不同——站点可能还会回来。
SUSPENDED_PHRASES = (
    "account suspended",
    "this account has been suspended",
    "website is currently unavailable",
    "this site has been suspended",
)

# Cloudflare / Akamai / 人机验证。这类页面返回 200 也可能是挑战页。
CHALLENGE_PHRASES = (
    "just a moment",
    "checking your browser",
    "cf-browser-verification",
    "challenge-platform",
    "enable javascript and cookies to continue",
    "ddos protection by",
    "attention required",
    # Akamai Bot Manager。200 + 标题 `Client Challenge` + 一句"页面某部分加载不了"。
    # 2026-11-30 评估集里 `khanacademy.org` 和 `addons.mozilla.org` 都是这种，
    # 原来判成 alive——把"我们被挡在门外"说成"站点正常"，比判错更糟。
    "client challenge",
    "a required part of this site could",
    # WAF 拒绝页。`ups.com` 返回 200 + 标题 `Access Denied` + 这句。
    # 只收这一句整句，不收 "access denied"——后者会命中讲访问控制的正常文章。
    "you don't have permission to access",
)

# 正文低于这个长度才做停放判定。正常站点很少这么短。
SHORT_PAGE_CHARS = 2500

# 复检间隔（天）。按结论分级：死站不用天天看，临时失败要尽快回看。
RECHECK_DAYS = {
    "dead": 90,
    "parked": 90,
    "blocked": 14,
    "transient": 3,
    "alive": 30,
}

# 连续几次 transient 才认死。复检间隔 3 天，三次大约一周多。
FAILURE_THRESHOLD = 3


def _counter(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


# 哪些失败算"站点在变坏"的证据。判断标准只有一个：**服务器有没有应答**。
#
# 应答了（任何 4xx、重定向异常、内容超限、编码不认识）说明站点活着，只是我们用不了
# ——402 支付墙、400 拒绝这个请求、`asset_too_large` 是我们的上限、`redirect_loop`
# 是站点配置错。这些是稳定状态，不会因为再等三天就消失，累加下去只会把活站判死。
# 没应答（连接超时/重置、DNS 解析失败）和 5xx/52x 才是真的在坏。
#
# 实测（2026-11-30 库内 577 条 transient 按每站最近一次结论统计）：477 条是真失败
# （transport_failure 374、5xx 与 52x 合计 110 上下），另外 **100 条**是服务器应答过
# 的——402 支付墙 30、202 无正文 16、400 13、redirect_loop 13、asset_too_large 9，
# 再加 421/405/444/204/103/451/464/423/406、编码不认识、URL 不合法各一两条。
# 按"只要 transient 就累加"的口径，这 100 条活站会在一周后被判成 dead。
def counts_as_failure(reason):
    """这次 `transient` 该不该累加连续失败计数。"""
    code = (reason or "").removeprefix("download_")
    if code.startswith("http_"):
        try:
            return int(code[5:]) >= 500
        except ValueError:
            return False
    return code in {"transport_failure", "dns_failure"}


def escalate(verdict, failures=0, threshold=FAILURE_THRESHOLD, counted=True, *, reason):
    """把连续失败的 `transient` 升级成 `dead`，返回 (有效结论, 新计数)。

    单次 5xx 或超时不能判死——站点在维护、网络在抖，都可能。但同一个站跨三个
    复检周期（约一周）连续失败，就不是波动了。之前没有这一步，库里 578 条永远
    停在 `transient`，既不敢当死站丢掉，也不会自己好转。

    只有 `transient` 累加，其余结论一律清零。"连续"指的是**连续观察到失败**：
    `blocked` 是我们被反爬挡在门外（库里 953 条），没看到站点状态，不能算失败
    也不能算成功——它打断连续计数，但不下结论。`parked` 是确定的停放结论。

    同样是 `transient`，服务器应答过的那部分（402、400、`asset_too_large`、
    `redirect_loop`）也打断计数并清零，理由见 `counts_as_failure`。

    `counted=False` 用于同一天内的重复检测：两次相隔五分钟的抓取不是两份独立
    证据，把它们算成两次失败，`--force` 连跑两轮就能把站判死。

    `reason` 是必传的关键字参数，不给默认值：两种默认都会静默出错——默认"算失败"
    会让 402 支付墙一周后变成 `dead`，默认"不算"会让升级机制整个失效，而两者都
    不会报错。调用点只有一个（`check_sites`），没必要为省一个参数留这个坑。
    """
    if verdict == "transient":
        count = _counter(failures)
        if not counted:
            return "transient", count
        if not counts_as_failure(reason):
            return "transient", 0
        count += 1
        return ("dead" if count >= threshold else "transient"), count
    return verdict, 0


@dataclass
class SiteCheck:
    """一次站点检测的完整结论。"""

    verdict: str
    reason: str
    dns_ok: bool = False
    address: str | None = None
    http_status: int | None = None
    final_url: str | None = None
    elapsed_ms: int | None = None
    content_kind: str | None = None
    evidence: dict = field(default_factory=dict)


def _text_of(html):
    """粗略取正文：去掉 script/style，压掉标签和多余空白。"""
    stripped = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    stripped = re.sub(r"(?s)<[^>]+>", " ", stripped)
    stripped = re.sub(r"\s+", " ", stripped)
    return stripped.strip()


def _title_of(html):
    match = re.search(r"(?is)<title[^>]*>(.*?)</title>", html)
    return re.sub(r"\s+", " ", match.group(1)).strip() if match else ""


def _hit(phrases, haystack):
    lowered = haystack.lower()
    for phrase in phrases:
        if phrase in lowered:
            return phrase
    return ""


def classify_content(html, url=""):
    """按正文和链接判断页面是什么性质。

    返回 (content_kind, evidence)。content_kind 取 normal / parked / for_sale /
    placeholder / suspended / challenge 之一。

    停放判定要求"短语命中"且（标题命中 或 正文很短）：正常电商页也可能写
    "for sale"，但正文不会只有几百字。
    """
    title = _title_of(html)
    text = _text_of(html)
    short = len(text) <= SHORT_PAGE_CHARS
    evidence = {"title": title[:200], "text_chars": len(text)}

    challenge = _hit(CHALLENGE_PHRASES, title) or _hit(CHALLENGE_PHRASES, text[:3000])
    if challenge:
        evidence["matched"] = challenge
        return "challenge", evidence

    parked = _hit(PARKED_PHRASES, title)
    if not parked:
        title_hit = PARKED_TITLE.search(title)
        if title_hit:
            parked = f"title:{title_hit.group(0)[:40]}"
    if not parked and short:
        parked = _hit(PARKED_PHRASES, text)
    if parked:
        evidence["matched"] = parked
        return "for_sale", evidence

    suspended = _hit(SUSPENDED_PHRASES, title) or (_hit(SUSPENDED_PHRASES, text) if short else "")
    if suspended:
        evidence["matched"] = suspended
        return "suspended", evidence

    placeholder = _hit(PLACEHOLDER_PHRASES, title)
    if not placeholder and short:
        placeholder = _hit(PLACEHOLDER_PHRASES, text)
    if placeholder:
        evidence["matched"] = placeholder
        return "placeholder", evidence

    return "normal", evidence


def _status_of(code):
    """从 `download_http_403` 这类错误码里取状态码。"""
    match = re.search(r"download_http_(\d{3})", code or "")
    return int(match.group(1)) if match else None


def _origin(url):
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}/"


def _root_state(url, timeout):
    """探一下站点根路径，返回 (状态, HTTP 状态码, 页面)。

    为什么要这一步：`website_url` 常常是深路径（`unctad.org/en/Pages/...`），
    这种页面 404 说明**这个页面没了**，不代表站点没了。实测 dead 832 条里
    352 条是深路径 404，其中 `unctad.org`、`join-lemmy.org` 的首页都好好的。

    根路径能打开还不够——停放域名也会给 200。所以把页面返回给调用方去过一遍
    `classify_content`，别把停放页当成活站。
    """
    try:
        page = downloads.fetch(url, robots=False, timeout=timeout)
    except downloads.CollectionError as error:
        status = _status_of(error.code)
        if status in (401, 403, 429) or (error.code or "") == "robots_disallowed":
            return "blocked", status, None
        return "fail", status, None
    return "ok", page.status, page


def check_site(url, timeout=10):
    """抓一次站点并给出五类结论。

    失败也要给出结论，不能抛异常：检测是批量的，一条站点出错不该中断整批。
    """
    started = time.monotonic()
    # DNS 先单独解析一次：既把 IP 留作证据，也让"域名没了"和"页面打不开"分开。
    try:
        _parsed, _port, address = downloads.public_address(url)
    except downloads.CollectionError as error:
        elapsed = int((time.monotonic() - started) * 1000)
        return SiteCheck("dead", error.code or "invalid_url", elapsed_ms=elapsed)
    try:
        page = downloads.fetch(url, robots=False, timeout=timeout)
    except downloads.CollectionError as error:
        elapsed = int((time.monotonic() - started) * 1000)
        status = _status_of(error.code)
        code = error.code or ""
        if code == "robots_disallowed":
            return SiteCheck("blocked", "robots_disallowed", dns_ok=True, address=address,
                             elapsed_ms=elapsed)
        if status in (404, 410):
            # 深路径 404 不等于站点死了。探根路径再下结论。
            root = _origin(url)
            if root.rstrip("/") != url.rstrip("/"):
                state, root_status, root_page = _root_state(root, timeout)
                evidence = {"url_status": status, "root_url": root, "root_status": root_status}
                elapsed = int((time.monotonic() - started) * 1000)
                if state == "ok":
                    # 根路径 200 也可能是个停放页，再过一遍内容判定。
                    try:
                        kind, root_evidence = classify_content(
                            decode_text(root_page.body) if root_page.body else "", root)
                    except (UnicodeError, ValueError):
                        kind, root_evidence = "normal", {}
                    evidence["root_kind"] = kind
                    evidence.update({f"root_{k}": v for k, v in root_evidence.items()
                                     if k in ("title", "matched")})
                    if kind in ("for_sale", "suspended", "placeholder"):
                        return SiteCheck("parked", f"url_{status}_root_{kind}", dns_ok=True,
                                         address=address, http_status=status,
                                         elapsed_ms=elapsed, evidence=evidence)
                    if kind == "challenge":
                        return SiteCheck("blocked", f"url_{status}_root_challenge", dns_ok=True,
                                         address=address, http_status=status,
                                         elapsed_ms=elapsed, evidence=evidence)
                    return SiteCheck("alive", f"url_{status}_site_alive", dns_ok=True,
                                     address=address, http_status=status,
                                     elapsed_ms=elapsed, evidence=evidence)
                if state == "blocked":
                    return SiteCheck("blocked", f"url_{status}_root_blocked", dns_ok=True,
                                     address=address, http_status=status,
                                     elapsed_ms=elapsed, evidence=evidence)
            return SiteCheck("dead", f"http_{status}", dns_ok=True, address=address,
                             http_status=status, elapsed_ms=elapsed)
        if status in (202, 203, 204):
            # 服务器应答了，只是没有正文（202 = 已接受、204 = 无内容）。站点是活的。
            # 抓取层把非 200 一律当错误，那是为了资产采集（202 的正文多半是
            # `{"status":"queued"}`，当文件解析会产出垃圾记录），健康检查不该跟着错。
            return SiteCheck("alive", f"http_{status}_no_body", dns_ok=True, address=address,
                             http_status=status, elapsed_ms=elapsed)
        if status in (401, 403, 429):
            return SiteCheck("blocked", f"http_{status}", dns_ok=True, address=address,
                             http_status=status, elapsed_ms=elapsed)
        if status and status >= 500:
            return SiteCheck("transient", f"http_{status}", dns_ok=True, address=address,
                             http_status=status, elapsed_ms=elapsed)
        # 超时、连接重置、TLS 失败、重定向打转：先当临时失败，下次复检再确认。
        return SiteCheck("transient", code or type(error).__name__, dns_ok=True, address=address,
                         http_status=status, elapsed_ms=elapsed)

    elapsed = int((time.monotonic() - started) * 1000)
    try:
        html = decode_text(page.body) if page.body else ""
    except (downloads.CollectionError, UnicodeError, ValueError):
        # 编码识别不出来时按 UTF-8 兜底：停放页和挑战页几乎都是 ASCII，
        # 为了一个编码问题把整批检测打断不值得。
        html = page.body.decode("utf-8", "replace") if page.body else ""
    kind, evidence = classify_content(html, page.url or url)
    evidence["bytes"] = len(page.body)

    if kind == "challenge":
        return SiteCheck("blocked", "challenge_page", dns_ok=True, address=address, http_status=200,
                         final_url=page.url, elapsed_ms=elapsed, content_kind=kind,
                         evidence=evidence)
    if kind == "for_sale":
        return SiteCheck("parked", "domain_for_sale", dns_ok=True, address=address, http_status=200,
                         final_url=page.url, elapsed_ms=elapsed, content_kind=kind,
                         evidence=evidence)
    if kind == "suspended":
        return SiteCheck("parked", "account_suspended", dns_ok=True, address=address, http_status=200,
                         final_url=page.url, elapsed_ms=elapsed, content_kind=kind,
                         evidence=evidence)
    if kind == "placeholder":
        return SiteCheck("parked", "server_placeholder", dns_ok=True, address=address, http_status=200,
                         final_url=page.url, elapsed_ms=elapsed, content_kind=kind,
                         evidence=evidence)

    host = (urlsplit(page.url or url).hostname or "").removeprefix("www.")
    evidence["final_host"] = host
    return SiteCheck("alive", "ok", dns_ok=True, address=address, http_status=200, final_url=page.url,
                     elapsed_ms=elapsed, content_kind=kind, evidence=evidence)


def recheck_days(verdict, reason=None):
    """这个结论该隔几天再看。

    `transient` 分两档：真失败（没应答、5xx）3 天，因为站可能马上就回来；
    服务器应答过但用不了的（402 支付墙、`redirect_loop`、`asset_too_large`）
    给 30 天——那 100 条是稳定状态，三天后再看一遍结果一模一样，纯白探。
    """
    if verdict == "transient" and reason and not counts_as_failure(reason):
        return RECHECK_DAYS["alive"]
    return RECHECK_DAYS.get(verdict, 30)


def next_check_at(verdict, checked_at, reason=None):
    """按结论（和上次的原因）给下次复检时间（ISO 日期）。"""
    from datetime import date, timedelta

    try:
        base = date.fromisoformat(checked_at[:10])
    except (TypeError, ValueError):
        base = date.today()
    return (base + timedelta(days=recheck_days(verdict, reason))).isoformat()
