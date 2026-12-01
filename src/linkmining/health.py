"""站点存活与性质检测（Phase 2）。

入口发现回答的是"这站有没有投稿入口"，不回答"这站还活着吗"。库里 834 条 dead
是抓入口时顺带发现的，不是系统性检测——一个站今天 200、下个月变成停放页，
从 `entry_status` 上看不出来。

判定分五类，对应验收门槛"可区分正常、访问受限、临时失败、停放及持续失效"：

    alive      正常可访问
    parked     域名停放或待售（200，但内容不是真站点）
    blocked    站点活着但我们拿不到内容（401/403/429、Cloudflare 挑战、robots 拒绝、
               402 支付墙、451 法律原因、重定向打转）
    transient  没拿到应答（超时、连接重置、DNS 失败、5xx）——过几天可能就好，不能当死站
    dead       持续失效（DNS 无解析、404/410、域名过期）

`blocked` 和 `transient` 的分界线是**服务器有没有应答**，不是"我们顺不顺利"。这条线
划错过一次：402 支付墙、451、重定向打转原来都算 `transient`，结果 100 条活站按
"连续失败"的口径一周后会被判成 `dead`。现在结论和"算不算失败证据"共用
`FAILURE_CODES` 一张表（见 `failure_rule`），改一处不会只改半边。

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


# 抓取失败码 → (该判哪一类, 算不算"站点在变坏"的证据)。
#
# 判据只有一条：**服务器有没有应答**。
#
#   应答了（2xx 内容超限、任何 4xx、重定向异常）→ 站点活着，只是我们用不了。
#     这些是站点自身的稳定状态（402 支付墙、451 法律原因、重定向配错），再等三天
#     结果一模一样，累加下去只会把活站判死。
#   没应答（连接超时/重置、DNS 解析失败）和 5xx → 才可能是真的在坏。
#
# 一张表同时回答两个问题，是因为它们必须一致：结论改了、计数没改，就会重演
# 2026-11-30 那次——100 条活站挂在 `transient` 下，一周后会被连续失败判死。
#
# 实测（2026-11-30 库内 579 条 transient）：477 条是真失败（transport_failure 374、
# 5xx 与 52x 合计 96、dns_failure 7），另外 102 条是服务器应答过的——402 支付墙 30、
# 202 无正文 16、400 13、redirect_loop 13、asset_too_large 9，再加
# 421/405/444/464/451/423/406/204/103、编码不认识、URL 不合法各一两条。
FAILURE_CODES = {
    # 200 拿到了，只是内容超过我们的上限、或编码不认识。站点是活的。
    "asset_too_large": ("alive", False),
    "unsupported_content_encoding": ("alive", False),
    # 应答过，但我们到不了内容：重定向打转、缺 Location。
    "redirect_loop": ("blocked", False),
    "redirect_limit": ("blocked", False),
    "redirect_without_location": ("blocked", False),
    # 没应答，真的可能是站点在坏。
    "transport_failure": ("transient", True),
    "dns_failure": ("transient", True),
    # 我们自己的问题：出口代理挂了、策略拦了、URL 本身不合法、解析到非公网地址。
    # 既不能给站点下结论，也不能当成它在变坏的证据——否则自己的代理抖三下，
    # 一批站就被判死。
    "proxy_redirect_host_not_allowed": ("transient", False),
    "download_proxy_failure": ("transient", False),
    "invalid_url": ("transient", False),
    "non_public_address": ("transient", False),
}


def _http_rule(status):
    """按 HTTP 状态码给 (结论, 是否算失败证据)。

    404/410 在 `check_site` 里单独处理（要先回探根路径才知道是"页面没了"还是
    "站点没了"），正常不会走到这里。真走到了按 4xx 给 `blocked`——比 `dead`
    保守，判错也只是多探几次，不会把一个还能投稿的站扔掉。
    """
    if 200 <= status < 300:
        # 应答了，只是没有正文（202 已接受、204 无内容）。站点是活的。
        # 抓取层把非 200 一律当错误，那是为了资产采集（202 的正文多半是
        # `{"status":"queued"}`，当文件解析会产出垃圾记录），健康检查不该跟着错。
        return "alive", False
    if status == 408 or status >= 500:
        return "transient", True
    if 400 <= status < 500:
        # 402 支付墙、451 法律原因、400 拒绝这个请求、421/423/405/406/444 各种拒绝：
        # 服务器答了话，站点活着，只是不给我们看。
        return "blocked", False
    # 1xx/3xx 收尾异常，看不清站点状态。
    return "transient", False


def failure_rule(code):
    """抓取失败码 → (结论, 是否算失败证据)。未知码一律"看不清、不算证据"。

    保守方向是刻意选的：未知码算失败，会让一次代码改动把一批站慢慢判死；
    不算失败最多是多探几次。
    """
    code = (code or "").removeprefix("download_")
    if code.startswith("http_"):
        digits = code[5:]
        return _http_rule(int(digits)) if digits.isdigit() else ("transient", False)
    return FAILURE_CODES.get(code, ("transient", False))


def verdict_of_failure(code):
    """抓取失败时该给什么结论。"""
    return failure_rule(code)[0]


def counts_as_failure(reason):
    """这次失败该不该累加连续失败计数。"""
    return failure_rule(reason)[1]


# 这些失败说明**我们这一侧**出了问题，不是站点的：出口代理挂了、策略拦了、
# 解析器返回了非公网地址。单条无所谓（判 transient、不计失败），但一批里占比过高
# 就是本机网络坏了——2026-11-30 那次 579 个站里有 507 个是这么来的。
ENVIRONMENT_CODES = frozenset({"non_public_address", "download_proxy_failure",
                               "proxy_redirect_host_not_allowed"})


def is_environment_failure(reason):
    """这次失败是不是我们自己的问题。"""
    return (reason or "").removeprefix("download_") in ENVIRONMENT_CODES


def escalate(verdict, failures=0, threshold=FAILURE_THRESHOLD, counted=True, *, reason):
    """把连续失败的 `transient` 升级成 `dead`，返回 (有效结论, 新计数)。

    单次 5xx 或超时不能判死——站点在维护、网络在抖，都可能。但同一个站跨三个
    复检周期（约一周）连续失败，就不是波动了。之前没有这一步，库里 578 条永远
    停在 `transient`，既不敢当死站丢掉，也不会自己好转。

    只有 `transient` 累加，其余结论一律清零。"连续"指的是**连续观察到失败**：
    `blocked` 是我们被反爬挡在门外（库里 950 多条），没看到站点状态，不能算失败
    也不能算成功——它打断连续计数，但不下结论。`parked` 是确定的停放结论。

    `transient` 里还有"不算证据"的少数（出口代理挂了、URL 不合法），由
    `counts_as_failure` 判，理由见 `FAILURE_CODES`。

    `counted=False` 用于同一天内的重复检测：两次相隔五分钟的抓取不是两份独立
    证据，把它们算成两次失败，`--force` 连跑两轮就能把站判死。

    `reason` 是必传的关键字参数，不给默认值：两种默认都会静默出错——默认"算失败"
    会让自己的出口代理抖三下就把一批站判死，默认"不算"会让升级机制整个失效，而两者
    都不会报错。调用点只有一个（`check_sites`），没必要为省一个参数留这个坑。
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


# 这些原因本身就是"站点/页面确实没了"，不靠连续失败升级得到。
# 404/410 是服务器明确说"这个地址没有"，`no_url` 是数据里压根没网址，
# `dns_nxdomain` 是 DoH 明确回答"这个域名不存在"。
TERMINAL_DEAD = frozenset({"http_404", "http_410", "no_url", "dns_nxdomain"})


def is_failure_code(reason):
    """这个 reason 是不是一次抓取失败（而不是"抓到了、内容是 X"）。"""
    code = (reason or "").removeprefix("download_")
    return code in FAILURE_CODES or code.startswith("http_")


def reconcile(verdict, reason, failures=0, threshold=FAILURE_THRESHOLD):
    """按现行规则重算库里存着的结论，返回 (结论, 计数, 是否改动)。

    库里的结论可能是旧规则写的。2026-11-30 之前"解析失败直接判死"，留下 476 条
    `dead` + `dns_failure` + 连续失败 **0** 次——现行规则里这个组合不可能出现：
    `dns_failure` 判 `transient` 并计数，要跨三个复检周期才升级成 `dead`。

    不修的话它们要等 90 天（`dead` 的复检间隔）才走新规则，期间等于把 476 个站
    从清单里静默移除三个月。这正是上一轮那条事故的同一类代价，只是发生在规则切换时。

    三种情况：
      1. 终局原因（404/410/no_url）→ `dead`、计数归零。
      2. 失败码 → 结论和计数由 `FAILURE_CODES` 决定，计数只有 0 或 >=阈值两种合法值。
      3. 成功路径的原因（`ok` / `challenge_page` / `domain_for_sale` / `url_404_site_alive`…）
         → 结论就是当时看到的那个，只要求计数为 0。

    只改**可以证明**不自洽的记录，不做"顺手重判"：重判要联网，而 `reconcile` 的
    意义正是在网络不可用时也能把账做平。
    """
    count = _counter(failures)
    if reason in TERMINAL_DEAD:
        expected = ("dead", 0)
    elif is_failure_code(reason):
        if not counts_as_failure(reason):
            expected = (verdict_of_failure(reason), 0)
        else:
            expected = ("dead" if count >= threshold else "transient", count)
    else:
        expected = (verdict, 0)
    return expected[0], expected[1], expected != (verdict, count)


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
        # 解析失败**不能直接判死**。2026-11-30 实测：14 并发跑 579 个站，从第 62 条
        # 起解析器切到 fake-IP 模式，全部返回 `198.18.2.x`（RFC 2547 测试段）这类
        # 非公网地址，505 个站被判成 `dead` 写进库——串行重查时它们全部正常解析，
        # 其中 2 条当场抓通 200。一次解析器抖动就能把一批活站扔进 90 天不复检的桶里。
        #
        # 现在交给连续失败升级：同一个站跨三个复检周期都解析不出来才认死。
        # `dns_failure` 计入失败证据；`non_public_address`（我们的 SSRF 防护拒绝）
        # 和 `invalid_url`（数据问题）不算，见 FAILURE_CODES。
        return SiteCheck(verdict_of_failure(error.code), error.code or "invalid_url",
                         elapsed_ms=elapsed)
    # 解析拿到的是代理的虚拟地址，说明本机解析器在"撒谎"——它对不存在的域名也返回
    # 地址。这种情况必须另找一份事实，否则死域名会被记成"连接失败"（`transient`），
    # 永远等不到 `dead`。见 `downloads.dns_status`。
    if downloads.is_virtual_address(address) and downloads.dns_status(_parsed.hostname) == 3:
        elapsed = int((time.monotonic() - started) * 1000)
        return SiteCheck("dead", "dns_nxdomain", dns_ok=False, address=address,
                         elapsed_ms=elapsed,
                         evidence={"dns_status": 3, "proxy_virtual_address": True})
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
        # 结论交给 failure_rule：一张表同时决定"判哪一类"和"算不算失败证据"。
        #
        # 这里原来是三条 if 链（202/203/204 判活、401/403/429 判受限、其余全 transient），
        # 402 支付墙、451 法律原因、400、421/423/405/406/444 就是从最后那个缺口漏进
        # `transient` 的——一周后会被连续失败判死，日志上看不出任何异常。
        verdict, _counted = failure_rule(code)
        return SiteCheck(verdict, code or type(error).__name__, dns_ok=True, address=address,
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
    # 走的是 TUN 代理的虚拟地址（`198.18.0.0/15`），不是站点的真实 IP。结论不受影响，
    # 但要能看出来——否则事后看到 `address=198.18.2.43` 会以为抓错了地方。
    if downloads.is_virtual_address(address):
        evidence["proxy_virtual_address"] = True
    # 证书没过校验、降级抓到的内容。结论照给（内容可能是真的），但必须留痕：
    # 2026-11-30 之前这里静默降级，谁也不知道哪些 `alive` 是在不校验证书的前提下
    # 得出的。根因是系统证书库缺 Cloudflare 新根，见 `downloads._trusted_context`。
    if getattr(page, "tls_unverified", False):
        evidence["tls_unverified"] = True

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


def recheck_days(verdict):
    """这个结论该隔几天再看。

    只看结论，不看原因。上一轮按 `reason` 分过档（"应答过但用不了"给 30 天），
    那是在结论本身没修对的前提下打的补丁——402 支付墙被塞在 `transient` 里，
    只能靠原因把它捞出来给长间隔。现在它们已经是 `blocked`，分档跟着结论走：
    反爬挡住（blocked 的 86%）和支付墙都在 14 天这一档，差的那 5 次/天不值得
    再养一条特例规则。
    """
    return RECHECK_DAYS.get(verdict, 30)


def utc_today():
    """今天的 UTC 日期（ISO 格式）。

    所有时间戳都是 UTC 写库的（`datetime.now(UTC).isoformat()`、SQLite 的
    `datetime('now')`、JS 的 `toISOString()`），所以**日期比较也必须用 UTC**。
    用 `date.today()` 会拿到本地日期：在 UTC 之后的时区（PST 下午 4 点以后），
    本地还是 30 号、UTC 已经是 1 号，同一天内的重复检测就被当成新证据——
    `--force` 连跑两轮就能把一个站判死，正是 `counted` 这道防呆要防的事。
    """
    from datetime import UTC, datetime

    return datetime.now(UTC).date().isoformat()


def next_check_at(verdict, checked_at):
    """按结论给下次复检时间（ISO 日期）。"""
    from datetime import date, timedelta

    try:
        base = date.fromisoformat(checked_at[:10])
    except (TypeError, ValueError):
        base = date.fromisoformat(utc_today())
    return (base + timedelta(days=recheck_days(verdict))).isoformat()
