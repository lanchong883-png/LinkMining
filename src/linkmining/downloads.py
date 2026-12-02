import http.client
import ipaddress
import os
import re
import socket
import ssl
import time
import zlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TypedDict
from urllib.parse import quote, urlencode, urljoin, urlsplit

import certifi
import httpx

MAX_BYTES = 8 * 1024 * 1024
# 6 跳对 http→https→www→语言目录 这类链式跳转不够用，实测有 206 条卡在这里。
REDIRECT_HOPS = 12
FORMATS = {"csv": "csv", "json": "json", "xlsx": "xlsx", "md": "markdown",
           "markdown": "markdown", "html": "html", "htm": "html", "pdf": "pdf"}
USER_AGENT = "LinkMining/0.1"
# 声明支持压缩。原来固定发 `identity`（"别压缩，我自己解"），本意是省掉解压步骤，
# 结果撞上一类 CDN/WAF：**不声明压缩就挂起不应答**。实测 `www.canada.ca` 用
# `identity` 连 30 秒都不回一个字，改成 `gzip, deflate` 立刻 200，稳定复现 4/4。
# 只声明这两种——br/zstd 要额外依赖，解不了反而会判 `unsupported_content_encoding`。
ACCEPT_ENCODING = "gzip, deflate"

_REQUEST_DELAY = 0.0
_LAST_REQUEST: dict[str, float] = {}
_ROBOTS: dict[str, list[tuple[bool, str]]] = {}


def set_request_delay(seconds):
    """Minimum interval between two requests to the same host, in seconds."""
    global _REQUEST_DELAY
    _REQUEST_DELAY = max(0.0, float(seconds))


def throttle(host):
    if _REQUEST_DELAY <= 0 or not host:
        return
    wait = _LAST_REQUEST.get(host, 0.0) + _REQUEST_DELAY - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _LAST_REQUEST[host] = time.monotonic()


def parse_robots(text):
    groups = []
    current = None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        field, value = line.split(":", 1)
        field, value = field.strip().lower(), value.strip()
        if field == "user-agent":
            if current is None or current[1]:
                current = ([], [])
                groups.append(current)
            current[0].append(value.lower())
        elif field in {"allow", "disallow"} and current is not None and value:
            current[1].append((field == "allow", value))
    rules = []
    for agents, group in groups:
        if "*" in agents or USER_AGENT.lower() in agents:
            rules.extend(group)
    return rules


def robots_pattern(pattern):
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    return re.compile("^" + ".*".join(re.escape(part) for part in body.split("*")) + ("$" if anchored else ""))


def robots_allowed(url):
    """Check the host's robots.txt, caching one rule set per scheme and host."""
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return True
    root = f"{parsed.scheme}://{parsed.netloc}"
    if root not in _ROBOTS:
        try:
            document = fetch(root + "/robots.txt", robots=False)
            _ROBOTS[root] = parse_robots(document.body.decode("utf-8", "replace")[:512_000])
        except CollectionError:
            _ROBOTS[root] = []
    rules = _ROBOTS[root]
    if not rules:
        return True
    path = parsed.path or "/"
    allowed, best = True, -1
    for allow, pattern in rules:
        if robots_pattern(pattern).match(path):
            length = len(pattern)
            if length > best or (length == best and allow):
                allowed, best = allow, length
    return allowed


class CollectionError(Exception):
    def __init__(self, code, retry=False, delay=0):
        super().__init__(code)
        self.code = code
        self.retry = retry
        self.delay = delay


@dataclass
class Download:
    body: bytes
    url: str
    content_type: str
    etag: str | None = None
    last_modified: str | None = None
    unchanged: bool = False
    # 状态码和跳转链。fetch 只在 200 时返回，所以 status 恒为 200；
    # 保留它是为了让调用方拿到"确认过的 200"，而不是自己假设。
    status: int = 200
    # 跳转经过的地址（不含最终地址）。Phase 5 要判断链接是否被重定向到别处。
    redirects: tuple[str, ...] = ()
    # 这次抓取关掉了证书校验。证书过期/自签名的站，浏览器给警告但内容仍是公开的，
    # 所以降级重试一次——但**必须留下痕迹**：静默降级等于我们对一批站悄悄不校验
    # 证书，谁也不知道哪些结论是在这个前提下得出的。
    tls_unverified: bool = False


def _header_text(value):
    """修掉响应头里的非 ASCII 乱码。

    HTTP 头按 RFC 是 Latin-1，但很多服务器直接塞 UTF-8 字节。`chrome.google.com`
    的 301 把标题里的 `–` 放进 `Location`，`http.client` 按 Latin-1 解出来变成
    `â`（三字节 mojibake），拿去请求要么 404、要么在 `encode('ascii')` 上崩掉。
    实测这一条被记成 `invalid_url`——一个活得好好的站，因为我们读不懂一个破折号。

    对中日韩站点尤其常见：路径里带本国文字是常态。
    """
    if not value:
        return value
    try:
        return value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def _request_target(parsed):
    """把 path + query 拼成可以直接发出去的请求行目标。

    `http.client` 最后会对请求行做 `encode('ascii')`，所以非 ASCII 必须先百分号
    编码。`safe` 里保留 `%`，避免把已经编码过的 `%20` 变成 `%2520`。
    """
    path = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=~")
    query = quote(parsed.query, safe="=&%?/:@!$'()*+,;~")
    return f"{path}?{query}" if query else path


# TUN 代理的 fake-IP 段（RFC 2547 基准测试段）。见 `public_address()` 里的说明。
_PROXY_VIRTUAL = ipaddress.ip_network("198.18.0.0/15")

# DNS-over-HTTPS 端点。只在**本机解析器不可信**时才用（见 `dns_status`）。
#
# 给一组而不是一个，是因为单个端点会静默失效：实测连续查了一千多次之后
# `https://1.1.1.1/dns-query` 开始被 RST（`WinError 10054`），而同一时刻
# `dns.google`、`cloudflare-dns.com`、`doh.pub` 全部正常。DoH 一挂，"域名不存在"
# 就查不出来，`dead` 会静默退化成 `transient`——118 条评估集上直接从 22 条掉到 8 条，
# 而日志上看不出任何异常。
#
# 用域名而不是裸 IP：`1.1.1.1` 这种直连 IP 更容易被出口策略拦掉。
DOH_ENDPOINTS = tuple(
    item.strip() for item in
    (os.environ.get("LINKMINING_DOH")
     or "https://dns.google/resolve,https://cloudflare-dns.com/dns-query,https://doh.pub/dns-query").split(",")
    if item.strip()
)
_DNS_STATUS: dict[str, int | None] = {}
class _DohState(TypedDict):
    """DoH 熔断状态。三个值的类型不同，混在一个裸 dict 里 `+= 1` 就没法检查了。"""

    active: str | None
    consecutive_failures: int
    gave_up: bool


_DOH_STATE: _DohState = {"active": DOH_ENDPOINTS[0] if DOH_ENDPOINTS else None,
                         "consecutive_failures": 0, "gave_up": False}


def is_virtual_address(address):
    """这个地址是不是本机 TUN 代理的虚拟地址（而不是站点的真实 IP）。"""
    try:
        return ipaddress.ip_address(address) in _PROXY_VIRTUAL
    except ValueError:
        return False


def doh_stats():
    """DoH 这一轮的运行状况，给 CLI 汇总用。

    `gave_up` 为真说明这一轮**没有**在查域名存在性——此时 `dead` 只会来自 404/410，
    NXDOMAIN 那部分全部漏掉。看到它就该知道"dead 变少了"不是站点变好了。
    """
    return dict(_DOH_STATE)


def _doh_query(host):
    """按顺序试端点，成功的那个提到最前面。返回 Status，全失败返回 None。"""
    order = [_DOH_STATE["active"]] + [e for e in DOH_ENDPOINTS if e != _DOH_STATE["active"]]
    for endpoint in order:
        if not endpoint:
            continue
        try:
            with httpx.Client(timeout=8, trust_env=False) as client:
                response = client.get(endpoint, params={"name": host, "type": "A"},
                                      headers={"accept": "application/dns-json"})
                if response.status_code == 200:
                    status = int(response.json().get("Status", -1))
                    _DOH_STATE["active"] = endpoint
                    _DOH_STATE["consecutive_failures"] = 0
                    return status
        except (httpx.HTTPError, ValueError, TypeError):
            continue
    _DOH_STATE["consecutive_failures"] += 1
    # 连续三次全端点失败就认为这一轮查不了，别让每条站点都白等 24 秒。
    if _DOH_STATE["consecutive_failures"] >= 3:
        _DOH_STATE["gave_up"] = True
    return None


def dns_status(host):
    """用 DoH 查域名的真实状态，绕开本机解析器。返回 DoH 的 Status，查不了返回 None。

    为什么需要这一步：TUN 代理的 fake-IP 模式**对任何域名都返回虚拟地址**，包括
    根本不存在的域名。实测 `this-domain-really-does-not-exist-xyz123.com` 照样拿到
    `198.18.3.168`，于是 `getaddrinfo` 永远不抛异常——`dns_failure` 在这台机器上
    永远不会触发，**死域名全被记成 `transport_failure`**（TLS 握手超时）。

    代价很直接：118 条评估集里 `dead` 召回从 1.0 掉到 0.36，16 条真死站变成
    `transient`。判定规则没错，是我们拿到的事实是假的。

    只认 `Status == 3`（NXDOMAIN）——这是"域名不存在"的权威结论，和 404 一样是终局
    证据。其它状态（0 有记录、2 SERVFAIL、5 REFUSED）一律不下结论：A 记录为空可能
    只是 AAAA-only，SERVFAIL 更是临时故障，拿它判死会误杀。

    按 hostname 缓存：一轮全量 13915 条只对应 11560 个域名，重复的不用再查。
    """
    if not DOH_ENDPOINTS or not host or _DOH_STATE["gave_up"]:
        return None
    if host in _DNS_STATUS:
        return _DNS_STATUS[host]
    status = _doh_query(host)
    _DNS_STATUS[host] = status
    return status


def public_address(url):
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise CollectionError("invalid_url") from None
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
            or port not in (None, 443 if parsed.scheme == "https" else 80)):
        raise CollectionError("invalid_url")
    port = port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
    except OSError:
        raise CollectionError("dns_failure", retry=True) from None
    addresses = [info[4][0] for info in infos]
    # 只要有一个公网地址就能连——我们只连一个。原来要求"所有地址都是公网"，
    # 于是带一条内网 AAAA（`fe80::`、`::1`）的站被整个拒掉，而这些站用 IPv4 明明能开。
    usable = [address for address in addresses if ipaddress.ip_address(address).is_global]
    if usable:
        return parsed, port, usable[0]
    # 走到这里说明没有公网地址。**先看是不是 TUN 代理的虚拟地址**——这一步原来漏了，
    # 代价很大。
    #
    # 本机出口的 TUN 客户端在 fake-IP 模式下把每个域名都解析到 `198.18.0.0/15`
    # （RFC 2547 基准测试段），真正的路由由代理按域名做。这个地址**能连、能拿到真内容**：
    # TLS 证书是站点自己的（`example.com` 返回的是 `Cloudflare TLS Issuing ECC CA 3`
    # 签发的真证书，SAN 也对），代理只转发 TCP，不做 MITM。
    #
    # 而 `is_global` 对这一段返回 False，于是我们把它当成"数据里写了个内网地址"直接拒掉，
    # 从来没去连过。2026-11-30 那次 579 个站里 505 个被判 `dead`，根因就是这个——
    # 不是解析器坏了，是**我们自己拒绝了唯一可用的通路**。当时误判成环境故障，
    # 又把 178 条改成 `transient` 等"网络恢复"，其实网络一直是好的。
    #
    # SSRF 防护不受影响：127.0.0.1、10/8、192.168/16、169.254.169.254 这些仍然拒绝，
    # 它们不会落进这一段。虚拟地址连到哪儿由代理决定，而我们对所有流量本来就已经
    # 信任代理（它就是默认出口）。
    virtual = [address for address in addresses if is_virtual_address(address)]
    if virtual:
        virtual.sort(key=lambda address: ipaddress.ip_address(address))
        return parsed, port, virtual[0]
    raise CollectionError("non_public_address")


def _trusted_context():
    """建立一个**新**的校验上下文，同时装载 certifi 与系统证书库。

    为什么不能只靠 `ssl.create_default_context()`：
    Windows 上它读的是注册表里的 `ROOT` 存储，而某些根证书（新签发的中转 CA）
    要等系统更新才进来；`example.com` 现在挂在 `Cloudflare TLS Issuing ECC CA 3`
    下面，这个中间证书的根在两边库都没有，于是 TLS 握手在**我们这一侧**失败——
    不是站点证书有问题。2026-11-30 之前 `fetch` 把这种失败当成"站点证书不可信"
    降级成 `verify_mode=CERT_NONE` 重试，等于对所有这类站点都不再校验证书。这是
    安全漏洞，不只是判定错误。

    certifi 和系统库互相不覆盖：certifi 更新快但缺企业内网根，系统库有内网根但
    更新慢。两个都装，取并集。`load_verify_locations` 是加不是替换，所以顺序无关。
    """
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=certifi.where())
    return context


class PublicConnection(http.client.HTTPConnection):
    def __init__(self, host, port, address, tls, timeout=15, insecure=False):
        super().__init__(host, port, timeout=timeout)
        self.address = address
        self.tls = tls
        self.insecure = insecure
        # http.client 的 default_port 固定是 80，连 443 时会发出 `Host: host:443`。
        # nginx 见到带端口的 Host 会 301 回规范域名，而这个 301 的 Location 又是自己，
        # 于是原地打转——206 条 `redirect_limit` 的根因就在这一行。
        self.default_port = port

    def connect(self):
        self.sock = socket.create_connection((self.address, self.port), self.timeout)
        if self.tls:
            # 每次新建上下文：上下文不是线程安全的，14 并发共用一个可能互相踩。
            context = _trusted_context()
            if self.insecure:
                # 证书过期/自签名的站，浏览器给警告但内容仍是公开的。抓正文时降级一次，
                # 由 fetch 记录降级事实，而不是直接放弃整个站点。
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            self.sock = context.wrap_socket(self.sock, server_hostname=self.host)


def approved_proxy(url):
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    hosts = {name.strip().lower() for name in os.environ.get("LINKMINING_PROXY_DOWNLOAD_HOSTS", "").split(",")}
    if (parsed.scheme == "https" and parsed.hostname in hosts and "." in parsed.hostname
            and parsed.hostname.rsplit(".", 1)[-1].isalpha()
            and parsed.username is None and port in (None, 443)):
        return os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    return None


def proxy_download(url, proxy, headers):
    """Use an explicitly approved platform egress proxy for configured public hosts."""
    try:
        with httpx.Client(proxy=proxy, trust_env=False, verify=_trusted_context(), timeout=15) as client:
            with client.stream("GET", url, headers=headers) as response:
                if response.is_redirect:
                    location = _header_text(response.headers.get("location"))
                    if not location:
                        raise CollectionError("redirect_without_location")
                    target = urljoin(url, location)
                    if not approved_proxy(target):
                        raise CollectionError("proxy_redirect_host_not_allowed")
                    return target
                if response.status_code == 304:
                    return Download(b"", url, "", unchanged=True)
                if response.status_code != 200:
                    delay = response.headers.get("retry-after", "")
                    raise CollectionError(f"download_http_{response.status_code}",
                                          response.status_code == 429 or response.status_code >= 500,
                                          int(delay) if delay.isdecimal() else 0)
                # 走代理时同样要解压：这条路径原来直接对任何非 identity 的编码判失败，
                # 而现在我们主动声明了 `gzip, deflate`，不解就等于自己把路堵死。
                body = bytearray()
                for chunk in response.iter_raw(chunk_size=64 * 1024):
                    body.extend(chunk)
                    if len(body) > MAX_BYTES:
                        raise CollectionError("asset_too_large")
                body = _decode_body(bytes(body), response.headers.get("content-encoding", "identity"))
                return Download(body, url, response.headers.get("content-type", ""),
                                response.headers.get("etag"), response.headers.get("last-modified"))
    except httpx.RequestError:
        raise CollectionError("download_proxy_failure", retry=True) from None


def _inflate(body, wbits):
    """解压但**不无限膨胀**：输出一旦超过 `MAX_BYTES` 就停手。

    压缩炸弹是真实存在的（几 KB 的 gzip 能展开到几个 GB）。原来的
    `gzip.decompress(body)` 没有上限，一个恶意/配置错误的站点就能把进程的内存吃光。
    """
    engine = zlib.decompressobj(wbits)
    out = engine.decompress(body, MAX_BYTES + 1)
    if len(out) > MAX_BYTES:
        raise CollectionError("asset_too_large")
    return out


def _decode_body(body, encoding):
    """服务器无视 `Accept-Encoding` 声明时仍会压缩，解压而不是判失败。

    实测 10 条 `unsupported_content_encoding` 全部是站点忽略声明、照样返回 gzip
    的正文——内容本身完全正常，只是我们的读取逻辑没跟上。
    """
    encoding = (encoding or "identity").lower().strip()
    if encoding in ("", "identity"):
        return body
    try:
        if encoding == "gzip":
            return _inflate(body, 16 + zlib.MAX_WBITS)
        if encoding == "deflate":
            try:
                return _inflate(body, zlib.MAX_WBITS)
            except zlib.error:
                return _inflate(body, -zlib.MAX_WBITS)
    except (OSError, zlib.error):
        raise CollectionError("unsupported_content_encoding") from None
    raise CollectionError("unsupported_content_encoding")


def fetch(url, validators=None, robots=True, timeout=15):
    current = url
    seen = set()
    # 证书降级只对本次抓取生效，避免把一次妥协扩散到别的站点。
    insecure = False
    # 有些站的 301 是"带 cookie 才放行"：不带就 301 回同一个 URL，看起来像死循环。
    # httpx 自带 cookie jar 所以能过，裸 http.client 不会——206 条 `redirect_limit`
    # 大部分栽在这里。cookie 按 host 隔离，不跨站传递。
    cookies: dict[str, dict[str, str]] = {}
    chain: list[str] = []
    for _ in range(REDIRECT_HOPS):
        # 循环检测要放在请求之前：206 条 `redirect_limit` 里有相当一部分是
        # http→https→www 之间来回跳，跑满次数只是浪费请求，结论其实早就有了。
        if current in seen:
            raise CollectionError("redirect_loop")
        seen.add(current)
        if robots and not robots_allowed(current):
            raise CollectionError("robots_disallowed")
        # 请求头不能太"裸"。`www.canada.ca` 的 WAF 对只有 `Host` + `User-Agent` 的请求
        # 直接挂起不应答（连 30 秒不吐一个字，最后变成 `transport_failure`），
        # 补上 `Accept` / `Connection` 就立刻 200。实测四种组合：
        #   只 UA + Accept-Encoding  → 挂起
        #   只 Accept-Encoding       → 挂起
        #   加 Accept: */*           → 200
        #   加 Connection: keep-alive → 200
        # 两个都加上：代价是每请求多几十字节，收益是不再把"站点正常、我们不像浏览器"
        # 记成"连不上"。
        headers = {"User-Agent": USER_AGENT, "Accept": "*/*",
                   "Accept-Encoding": ACCEPT_ENCODING, "Connection": "keep-alive"}
        if validators and validators["final_url"] == current:
            if validators["etag"]:
                headers["If-None-Match"] = validators["etag"]
            if validators["last_modified"]:
                headers["If-Modified-Since"] = validators["last_modified"]
        proxy = approved_proxy(current)
        if proxy:
            throttle(urlsplit(current).hostname)
            result = proxy_download(current, proxy, headers)
            if isinstance(result, Download):
                return result
            chain.append(current)
            current = result
            continue
        parsed, port, address = public_address(current)
        throttle(parsed.hostname)
        path = _request_target(parsed)
        next_url = None
        while True:
            connection = PublicConnection(
                parsed.hostname.encode("idna").decode(), port, address,
                parsed.scheme == "https", timeout, insecure=insecure,
            )
            try:
                jar = cookies.get(parsed.hostname)
                if jar:
                    headers["Cookie"] = "; ".join(f"{name}={value}" for name, value in jar.items())
                else:
                    headers.pop("Cookie", None)
                connection.request("GET", path, headers=headers)
                with connection.getresponse() as response:
                    for item in response.headers.get_all("Set-Cookie") or []:
                        pair = item.split(";", 1)[0].strip()
                        if "=" in pair:
                            name, value = pair.split("=", 1)
                            cookies.setdefault(parsed.hostname, {})[name.strip()] = value.strip()
                    if response.status in {301, 302, 303, 307, 308}:
                        location = _header_text(response.getheader("Location"))
                        if not location:
                            raise CollectionError("redirect_without_location")
                        next_url = urljoin(current, location)
                        break
                    if response.status == 304:
                        return Download(b"", current, "", unchanged=True, redirects=tuple(chain),
                                        tls_unverified=insecure)
                    if response.status != 200:
                        delay = response.getheader("Retry-After") or ""
                        raise CollectionError(f"download_http_{response.status}",
                                              response.status == 429 or response.status >= 500,
                                              int(delay) if delay.isdecimal() else 0)
                    length = response.getheader("Content-Length", "")
                    if length.isdecimal() and int(length) > MAX_BYTES:
                        raise CollectionError("asset_too_large")
                    body = response.read(MAX_BYTES + 1)
                    body = _decode_body(body, response.getheader("Content-Encoding", "identity"))
                    if len(body) > MAX_BYTES:
                        raise CollectionError("asset_too_large")
                    return Download(body, current, response.getheader("Content-Type", ""),
                                    response.getheader("ETag"), response.getheader("Last-Modified"),
                                    status=response.status, redirects=tuple(chain),
                                    tls_unverified=insecure)
            except ssl.SSLCertVerificationError:
                if insecure:
                    raise CollectionError("tls_verification_failed") from None
                # 证书有问题但内容公开：降级重试一次，同一次抓取内不再重复验证。
                insecure = True
                continue
            except (OSError, http.client.HTTPException):
                raise CollectionError("download_transport_failure", retry=True) from None
            except (ValueError, UnicodeError):
                raise CollectionError("invalid_url") from None
            finally:
                connection.close()
        chain.append(current)
        current = next_url
    raise CollectionError("redirect_limit")

def format_for(url, data, hinted=""):
    mime = data.content_type.lower().split(";")[0]
    if mime in {"text/html", "application/xhtml+xml"}:
        return "html"
    suffix = PurePosixPath(urlsplit(data.url).path).suffix.lower().lstrip(".")
    return FORMATS.get(suffix) or hinted or {
        "text/csv": "csv", "application/json": "json", "application/pdf": "pdf",
        "text/markdown": "markdown",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    }.get(mime, "unknown")


def sheet_export(url):
    parsed = urlsplit(url)
    parts = parsed.path.split("/")
    if parsed.hostname == "docs.google.com" and parts[:3] == ["", "spreadsheets", "d"] and len(parts) > 3:
        book = parts[3]
        if book and book != "e":
            return f"https://docs.google.com/spreadsheets/d/{book}/export?{urlencode({'format': 'xlsx'})}", "xlsx"
    return url, ""
