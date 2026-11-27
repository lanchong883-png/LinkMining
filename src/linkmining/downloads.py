import http.client
import ipaddress
import os
import socket
import ssl
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

import httpx


MAX_BYTES = 8 * 1024 * 1024
FORMATS = {"csv": "csv", "json": "json", "xlsx": "xlsx", "md": "markdown",
           "markdown": "markdown", "html": "html", "htm": "html", "pdf": "pdf"}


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
    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise CollectionError("non_public_address")
    addresses.sort(key=lambda address: ipaddress.ip_address(address).version)
    return parsed, port, addresses[0]


class PublicConnection(http.client.HTTPConnection):
    def __init__(self, host, port, address, tls):
        super().__init__(host, port, timeout=15)
        self.address = address
        self.tls = tls

    def connect(self):
        self.sock = socket.create_connection((self.address, self.port), self.timeout)
        if self.tls:
            self.sock = ssl.create_default_context().wrap_socket(self.sock, server_hostname=self.host)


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


def fetch(url, validators=None):
    current = url
    for _ in range(6):
        headers = {"User-Agent": "LinkMining/0.1", "Accept-Encoding": "identity"}
        if validators and validators["final_url"] == current:
            if validators["etag"]:
                headers["If-None-Match"] = validators["etag"]
            if validators["last_modified"]:
                headers["If-Modified-Since"] = validators["last_modified"]
        proxy = approved_proxy(current)
        if proxy:
            result = proxy_download(current, proxy, headers)
            if isinstance(result, Download):
                return result
            current = result
            continue
        parsed, port, address = public_address(current)
        connection = PublicConnection(parsed.hostname.encode("idna").decode(), port, address, parsed.scheme == "https")
        path = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
        try:
            connection.request("GET", path, headers=headers)
            with connection.getresponse() as response:
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.getheader("Location")
                    if not location:
                        raise CollectionError("redirect_without_location")
                    current = urljoin(current, location)
                    continue
                if response.status == 304:
                    return Download(b"", current, "", unchanged=True)
                if response.status != 200:
                    delay = response.getheader("Retry-After") or ""
                    raise CollectionError(f"download_http_{response.status}",
                                          response.status == 429 or response.status >= 500,
                                          int(delay) if delay.isdecimal() else 0)
                if response.getheader("Content-Encoding", "identity").lower() != "identity":
                    raise CollectionError("unsupported_content_encoding")
                length = response.getheader("Content-Length", "")
                if length.isdecimal() and int(length) > MAX_BYTES:
                    raise CollectionError("asset_too_large")
                body = response.read(MAX_BYTES + 1)
                if len(body) > MAX_BYTES:
                    raise CollectionError("asset_too_large")
                return Download(body, current, response.getheader("Content-Type", ""),
                                response.getheader("ETag"), response.getheader("Last-Modified"))
        except ssl.SSLCertVerificationError:
            raise CollectionError("tls_verification_failed") from None
        except (OSError, http.client.HTTPException):
            raise CollectionError("download_transport_failure", retry=True) from None
        except (ValueError, UnicodeError):
            raise CollectionError("invalid_url") from None
        finally:
            connection.close()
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
