import csv
import hashlib
import io
import json
import re
import unicodedata
import zipfile
from collections.abc import Iterable, Sequence
from itertools import chain, islice
from pathlib import PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from .downloads import FORMATS, CollectionError

VERSION = "1"
URL = re.compile(r"https?://[^\s<>\[\]\"|)]+", re.I)
MARKDOWN_LINK = re.compile(r"!?\[([^\]]*)\]\(([^\s)]+)(?:\s+\"[^\"]*\")?\)")
DOMAIN = re.compile(r"(?:[\w-]+\.)+[a-z\u0080-\uffff]{2,}(?::\d+)?(?:/[^\s]*)?", re.I)
ALIASES = {
    "website_url": {"url", "website", "website url", "domain", "site", "site url", "link", "homepage", "website link"},
    "submission_url": {"submission url", "submit link", "submit url", "submission link", "write for us", "apply url"},
    "source_page_url": {"source page url", "source page", "referring page"},
    "target_url": {"target url", "destination url"},
    "category": {"category", "type", "opportunity type", "niche"},
    "pricing": {"price", "pricing", "cost", "fee", "free", "paid"},
    "link_type": {"link type", "link attribute", "dofollow", "rel"},
    "reciprocal": {"reciprocal", "reciprocal link"},
    "dr": {"dr", "domain rating"},
    "da": {"da", "domain authority"},
    "as": {"as", "authority score"},
}
TRACKING = {"fbclid", "gclid", "msclkid"}
SOCIAL_HOSTS = {
    "facebook.com",
    "x.com",
    "twitter.com",
    "linkedin.com",
    "instagram.com",
    "youtube.com",
    # Telegram channels and bots are not link opportunities: posts there carry no SEO value.
    "t.me",
    "telegram.me",
    "telegram.dog",
}
ASSET_HOSTS = {"github.com", "raw.githubusercontent.com", "docs.google.com"}

# Source spreadsheets ship with template rows (`example2.com`, `listing.example`). They look like
# real hosts, so they have to be rejected explicitly or they land in the library as resources.
PLACEHOLDER_TLDS = {"example", "test", "invalid", "localhost"}
PLACEHOLDER_HOSTS = {"example.com", "example.net", "example.org", "example.edu"}
PLACEHOLDER_HOST = re.compile(r"^example\d*\.(?:com|net|org)$", re.IGNORECASE)

# `examples.md` inside a README parses as a host because `.md` is a real ccTLD. Rejecting these
# suffixes costs a handful of Moldovan sites and stops every documentation link becoming a resource.
FILE_LIKE_TLD = {
    "md", "txt", "json", "csv", "tsv", "html", "htm", "pdf", "xlsx", "xls",
    "xml", "yml", "yaml", "log", "png", "jpg", "gif", "svg", "zip",
}

# Blog archive pages (`/blog/category/link-building/`) list articles about a topic; they are not
# places where a link can be placed.
ARCHIVE_PATH = re.compile(r"/(?:category|tag|author)/[^/]+/?$", re.IGNORECASE)
# Share widgets (`/submit?url=...`, `/share?url=...`) exist to post a link elsewhere.
SHARE_PATH = re.compile(r"/(?:share|sharer|intent|submit)/?$", re.IGNORECASE)
# Whole hosts whose every page is noise for this purpose. Matching the root only was not enough:
# once the query set grew from 13 to 38, reddit threads, extension listings, container blobs and
# product pages arrived as "resources" - 428 rows, 3.1% of the library. A submission target is a
# third-party site that accepts content, so content platforms, app stores, package registries and
# marketplaces are excluded by host rather than by path, because the problem is the whole site.
NON_OPPORTUNITY_SUFFIXES = (
    # Content platforms: the page is somebody else's post, not a place to submit one.
    "reddit.com", "quora.com", "medium.com", "dev.to", "hashnode.com",
    "deviantart.com", "producthunt.com", "crunchbase.com", "theverge.com",
    "stackoverflow.com", "pinterest.com", "notion.so",
    # App stores: a listing describes software; it does not accept content.
    "chrome.google.com", "chromewebstore.google.com", "addons.mozilla.org",
    "apps.microsoft.com", "play.google.com", "apps.apple.com",
    # Registries and mirrors: package indexes and blob endpoints.
    "ghcr.io", "npmjs.com", "pypi.org", "hub.docker.com", "docker.io", "gist.github.com",
    # Marketplaces: product and API listings.
    "amazon.com", "ebay.com", "etsy.com", "rapidapi.com",
)


def is_non_opportunity_host(hostname):
    """True when every page on this host is noise rather than a submission target."""
    host = (hostname or "").removeprefix("www.").lower().rstrip(".")
    if not host:
        return False
    return any(host == suffix or host.endswith("." + suffix) for suffix in NON_OPPORTUNITY_SUFFIXES)



def is_placeholder_host(hostname):
    host = (hostname or "").removeprefix("www.")
    if not host:
        return False
    return (
        host.rsplit(".", 1)[-1] in PLACEHOLDER_TLDS
        or host in PLACEHOLDER_HOSTS
        or bool(PLACEHOLDER_HOST.match(host))
    )

# 查询与 URL 特征到候选分类的映射，按具体到宽泛排序，先命中者优先。
CATEGORY_RULES = (
    ("guest_post", ("guest post", "guest posting", "write for us", "guest article")),
    ("profile", ("profile creation", "profile link", "profile backlink")),
    ("comment", ("blog comment", "commenting site", "comment link")),
    ("forum", ("forum post", "forum site", "community site", "niche community")),
    ("resource_page", ("resource page", "link building", "link building resource")),
    ("product_launch", ("product launch", "product submission", "startup launch", "launch site")),
    ("directory", ("directory", "directories", "listing site", "business listing", "web director")),
    ("backlink_list", ("backlink", "link list", "seo resource")),
)


def stable(*values):
    return hashlib.sha256(pack(values).encode()).hexdigest()


def pack(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))


def slug(value):
    return " ".join(re.sub(r"[\W_]+", " ", unicodedata.normalize("NFKC", str(value)).lower()).split())


def infer_category(query="", url=""):
    """Infer a candidate category from the discovery query, then from the asset URL."""
    for source in (query, url):
        text = slug(source)
        if not text:
            continue
        for category, keywords in CATEGORY_RULES:
            if any(keyword in text for keyword in keywords):
                return category
    return "unknown"


def text(data):
    for encoding in ("utf-8-sig", "gb18030", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeError:
            continue
    raise CollectionError("unsupported_text_encoding")


def fields(headers, cells):
    return {str(key or f"column_{i + 1}"): value for i, (key, value) in enumerate(zip(headers, cells, strict=False))}


def csv_records(data):
    decoded = text(data)
    try:
        dialect = csv.Sniffer().sniff(decoded[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    for index, row in enumerate(csv.DictReader(io.StringIO(decoded, newline=""), dialect=dialect), 2):
        yield str(index), {str(key): value for key, value in row.items()}


def json_records(value, path="$"):
    if isinstance(value, list):
        for index, entry in enumerate(value):
            yield from json_records(entry, f"{path}[{index}]")
    elif isinstance(value, dict):
        scalar = {key: entry for key, entry in value.items() if not isinstance(entry, (dict, list))}
        if any(slug(key) in ALIASES["website_url"] | ALIASES["submission_url"] for key in scalar):
            yield path, value
        else:
            children = [(key, entry) for key, entry in value.items() if isinstance(entry, (dict, list))]
            if children:
                for key, entry in children:
                    escaped = json.dumps(key, ensure_ascii=False)
                    yield from json_records(entry, f"{path}[{escaped}]")
            elif scalar:
                yield path, scalar
    elif isinstance(value, str):
        yield path, {"url": value}


def at_path(value, path):
    for key in path.split("."):
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


def xlsx_records(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if sum(entry.file_size for entry in archive.infolist()) > 64 * 1024 * 1024:
            raise CollectionError("xlsx_expanded_too_large")
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    url_columns = ALIASES["website_url"] | ALIASES["submission_url"] | ALIASES["source_page_url"]
    try:
        for sheet in book:
            cells = sheet.iter_rows(values_only=True)
            headers = next(cells, None)
            if not headers:
                continue
            names = {slug(str(cell)) for cell in headers if cell is not None}
            # `rows` 有四种来源（生成器、chain、切片后的 chain），类型只保证是"能迭代的行"。
            # 不标出来 mypy 会按第一条分支定成 Generator，后面每次 `chain(...)` 都算错。
            rows: Iterable[Sequence[object]] = cells
            if names & url_columns:
                start = 2
            elif any(isinstance(cell, str) and URL.search(cell) for cell in headers):
                start, rows = 1, chain([headers], cells)
            else:
                # 表头不规范时看前若干行：完全没有 URL 的表不是名单，只留一条表头记录作为证据。
                head = list(islice(cells, 20))
                if any(isinstance(value, str) and URL.search(value) for row in head for value in row if value is not None):
                    start, rows = 2, chain(head, cells)
                else:
                    yield f"{sheet.title}!header", {"sheet": sheet.title,
                                                    "headers": [str(cell) for cell in headers if cell is not None][:20]}
                    continue
            for index, row in enumerate(rows, start):
                if any(item is not None for item in row):
                    keys = headers if start == 2 else [None] * len(row)
                    yield f"{sheet.title}!{index}", fields(keys, row)
    finally:
        book.close()


def markdown_records(data):
    lines = text(data).splitlines()
    headers = None
    in_code = False
    for index, line in enumerate(lines, 1):
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_code = not in_code
        if in_code:
            continue
        if "|" in stripped:
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if index < len(lines) and re.fullmatch(r"[\s|:-]+", lines[index]) and "-" in lines[index]:
                headers = cells
            elif headers and not all(re.fullmatch(r":?-+:?", cell) for cell in cells):
                yield str(index), fields(headers, cells)
            continue
        headers = None
        if re.match(r"^(?:[-*+] |\d+[.)] )", stripped):
            for link_index, match in enumerate(MARKDOWN_LINK.finditer(stripped)):
                if not match[0].startswith("!"):
                    yield f"{index}:{link_index}", {"name": match[1], "url": match[2]}
            if not MARKDOWN_LINK.search(stripped):
                for link_index, found in enumerate(URL.findall(stripped)):
                    yield f"{index}:{link_index}", {"url": found.rstrip(".,;")}


def html_records(soup):
    container = soup.select_one("main, article") or soup
    for node in container.select("nav, footer, header, aside, script, style, form"):
        node.decompose()
    for table_index, table in enumerate(container.find_all("table")):
        rows = table.find_all("tr")
        if not rows:
            continue
        headers = [cell.get_text(" ", strip=True) for cell in rows[0].find_all("th")]
        start = 1 if headers else 0
        for row_index, row in enumerate(rows[start:], start):
            cells = []
            for cell in row.find_all("td", recursive=False):
                link = cell.find("a", href=True)
                cells.append(link["href"] if link else cell.get_text(" ", strip=True))
            if cells:
                yield f"table:{table_index}:{row_index}", fields(headers, cells) if headers else {
                    f"column_{index + 1}": cell for index, cell in enumerate(cells)
                }
    for index, link in enumerate(container.select("li a[href]")):
        if not link.find_parent("table"):
            yield f"list:{index}", {"url": link["href"], "name": link.get_text(" ", strip=True)}


def related_pages(soup, url):
    local = urlsplit(url).hostname
    for link in soup.select("a[href], link[rel=next][href]"):
        target = normalize_url(link["href"], url)
        if not target:
            continue
        parsed = urlsplit(target)
        if parsed.hostname == local and ("next" in (link.get("rel") or []) or slug(link.get_text()) in {"next", "next page"}):
            yield target
        elif parsed.hostname in {"docs.google.com", "github.com", "raw.githubusercontent.com"} or parsed.path.lower().endswith(tuple(f".{key}" for key in FORMATS if key not in {"html", "htm", "pdf"})):
            yield target


def parse(data, kind, url, json_path=None):
    try:
        next_urls = []
        if kind == "html":
            soup = BeautifulSoup(data, "html.parser")
            next_urls = list(dict.fromkeys(related_pages(soup, url)))
            rows = html_records(soup)
        elif kind == "csv":
            rows = csv_records(data)
        elif kind == "json":
            document = json.loads(text(data))
            if json_path:
                selected = at_path(document, json_path)
                if not isinstance(selected, list):
                    raise CollectionError("json_path_is_not_array")
                rows = ((f"{json_path}[{index}]", value if isinstance(value, dict) else {"url": value})
                        for index, value in enumerate(selected))
            else:
                rows = json_records(document)
        elif kind == "markdown":
            rows = markdown_records(data)
            next_urls = list(dict.fromkeys(
                link.rstrip(".,;")
                for link in URL.findall(text(data))
                if PurePosixPath(urlsplit(link).path).suffix.lower().lstrip(".") in {"csv", "json", "xlsx"}
            ))
        elif kind == "xlsx":
            rows = xlsx_records(data)
        else:
            raise CollectionError(f"unsupported_format_{kind}")
        records: list[tuple] = []
        for row in rows:
            if len(records) >= 25_000:
                raise CollectionError("record_limit")
            records.append(row)
        return records, next_urls
    except (ValueError, TypeError, OSError, csv.Error, zipfile.BadZipFile, InvalidFileException, RecursionError):
        raise CollectionError("invalid_asset") from None


def normalize_url(value, base=None):
    if not isinstance(value, str):
        return None
    link = MARKDOWN_LINK.search(value)
    value = link[2] if link else value.strip()
    if not value or any(ord(char) < 33 for char in value):
        return None
    if value.startswith("//"):
        value = "https:" + value
    elif DOMAIN.fullmatch(value) and not value.startswith(("https:", "http:")):
        value = "https://" + value
    elif base:
        value = urljoin(base, value)
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
            return None
        host = parsed.hostname.rstrip(".").encode("idna").decode().lower()
        # `www.example.com` and `example.com` are the same site, so they must share one identity.
        host = host.removeprefix("www.")
        if "." not in host or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z0-9-]+", host) or host.rsplit(".", 1)[-1].isdigit():
            return None
        port = parsed.port
        if port not in (None, 443 if parsed.scheme == "https" else 80):
            host += f":{port}"
        query = []
        for segment in parsed.query.split("&"):
            key = unquote(segment.split("=", 1)[0]).lower()
            if segment and key not in TRACKING and not key.startswith("utm_"):
                query.append(segment)
        return urlunsplit((parsed.scheme, host, parsed.path or "/", "&".join(query), parsed.fragment))
    except (UnicodeError, ValueError):
        return None


def map_record(original, asset_url, category="unknown", field_paths=None):
    hint = category
    mapped: dict[str, object] = {}
    for name, value in original.items():
        normalized = slug(name)
        for key, aliases in ALIASES.items():
            if normalized in aliases and value not in (None, ""):
                mapped.setdefault(key, value)
    for field, path in (field_paths or {}).items():
        value = at_path(original, path)
        if value is not None:
            mapped[field] = value
    website = normalize_url(mapped.get("website_url"), asset_url)
    submission = normalize_url(mapped.get("submission_url"), website or asset_url)
    source_page = normalize_url(mapped.get("source_page_url"), asset_url)
    target = normalize_url(mapped.get("target_url"))
    asset_host = (urlsplit(asset_url).hostname or "").removeprefix("www.")
    # A relative path resolves onto the source site, so it is a page of that site, not a resource.
    self_link = bool(website) and urlsplit(website).hostname == asset_host
    if self_link:
        website = None
    if not (website or submission or source_page):
        for value in original.values():
            if isinstance(value, str):
                match = MARKDOWN_LINK.search(value) or URL.search(value)
                candidate = normalize_url(
                    match[2] if match and match.re is MARKDOWN_LINK else match[0] if match else value,
                    asset_url,
                )
                # A guessed value that only resolves back to the source site is not a resource.
                if candidate and urlsplit(candidate).hostname != asset_host:
                    website = candidate
                    break
    if not (website or submission or source_page):
        return None, "source_or_platform_link" if self_link else "url_missing_or_invalid"
    website = website or submission or source_page
    parsed = urlsplit(website)
    hostname = parsed.hostname
    if is_placeholder_host(hostname):
        return None, "placeholder_host"
    if hostname.rsplit(".", 1)[-1].lower() in FILE_LIKE_TLD:
        return None, "url_missing_or_invalid"
    if ARCHIVE_PATH.search(parsed.path):
        return None, "url_missing_or_invalid"
    if SHARE_PATH.search(parsed.path) and "url=" in (parsed.query or ""):
        return None, "source_or_platform_link"
    if is_non_opportunity_host(hostname):
        return None, "non_opportunity_host"
    if hostname.removeprefix("www.") in SOCIAL_HOSTS | ASSET_HOSTS or hostname == asset_host:
        return None, "source_or_platform_link"
    site = urlunsplit((parsed.scheme, parsed.netloc, "/", "", ""))
    # A source `category`/`type`/`niche` column holds free text (often a whole tagline), so it is
    # only an inference input. Keeping it verbatim produced 147 "categories" including sentences.
    category = infer_category(mapped.get("category"), asset_url)
    if category == "unknown":
        category = hint
    if website != site and not submission and not source_page:
        site = website
    claims = {field: mapped[field] for field in ("pricing", "link_type", "reciprocal", "dr", "da", "as") if field in mapped}
    # Category is a property of a resource, not part of its identity: the same site reached
    # through two queries is one opportunity, not one per query.
    identifier = stable(hostname, submission or site, source_page, target)
    return (identifier, hostname, category, site, submission, source_page, target, claims), None
