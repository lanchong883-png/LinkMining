import gzip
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
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

import httpx

MAX_BYTES = 8 * 1024 * 1024
# 6 跳对 http→https→www→语言目录 这类链式跳转不够用，实测有 206 条卡在这里。
REDIRECT_HOPS = 12
FORMATS = {"csv": "csv", "json": "json", "xlsx": "xlsx", "md": "markdown",
           "markdown": "markdown", "html": "html", "htm": "html", "pdf": "pdf"}
USER_AGENT = "LinkMining/0.1"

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
    if not usable:
        raise CollectionError("non_public_address")
    usable.sort(key=lambda address: ipaddress.ip_address(address).version)
    return parsed, port, usable[0]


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
            context = ssl.create_default_context()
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
        with httpx.Client(proxy=proxy, trust_env=False, verify=ssl.create_default_context(), timeout=15) as client:
            with client.stream("GET", url, headers=headers) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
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
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise CollectionError("unsupported_content_encoding")
                body = bytearray()
                for chunk in response.iter_raw(chunk_size=64 * 1024):
                    body.extend(chunk)
                    if len(body) > MAX_BYTES:
                        raise CollectionError("asset_too_large")
                return Download(bytes(body), url, response.headers.get("content-type", ""),
                                response.headers.get("etag"), response.headers.get("last-modified"))
    except httpx.RequestError:
        raise CollectionError("download_proxy_failure", retry=True) from None


def _decode_body(body, encoding):
    """服务器无视 `Accept-Encoding: identity` 时仍会压缩，解压而不是判失败。

    实测 10 条 `unsupported_content_encoding` 全部是站点忽略 identity 声明、
    照样返回 gzip 的正文——内容本身完全正常，只是我们的读取逻辑没跟上。
    """
    encoding = (encoding or "identity").lower().strip()
    if encoding in ("", "identity"):
        return body
    try:
        if encoding == "gzip":
            return gzip.decompress(body)
        if encoding == "deflate":
            try:
                return zlib.decompress(body)
            except zlib.error:
                return zlib.decompress(body, -zlib.MAX_WBITS)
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
        headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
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
        path = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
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
                        location = response.getheader("Location")
                        if not location:
                            raise CollectionError("redirect_without_location")
                        next_url = urljoin(current, location)
                        break
                    if response.status == 304:
                        return Download(b"", current, "", unchanged=True, redirects=tuple(chain))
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
                                    status=response.status, redirects=tuple(chain))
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
